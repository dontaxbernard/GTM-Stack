"""`make win-back TENANT=acme CRM=hubspot|salesforce|csv FILES=invoices.csv NAME="Acme Supply"`: each customer who
stopped ordering or orders less, with whom to contact there, who owns the account, and an email that is ready to send.

Finds the slipping customers in the invoices (`make slipping` has the rules), looks each one up in the copy the last CRM
import or sync made (`out/crm/<crm>/warehouse.db`, at most 7 days old), and reads the chosen people's names, numbers and
opt-outs from the CRM as they are now, read-only. Writes two files to `out/win-back/`:

    win_back.csv    everyone on the slipping list: email ready, call them, check first, or do not contact
    win_back.html   the same as one page, with the largest of each and the emails to read

An unsure match is "check first" and has no email. To settle one, fill in `Right Record` (the company's id in the CRM)
or type yes under `OK To Contact` in a copy of the list, and give it back with `--answers`. A yes lasts until the
customer orders again, and never overrides somebody who asked not to be contacted.

Nothing is sent unless `--send` is given, and then only after a person at a terminal has read each email in full and
typed the number of emails, through the same checks and limits as `make outbound-send`. A customer gets one email for
each time they slip, and none within 90 days of any other. `--only` and `--skip` name a customer as the invoices do.

Optional: every option of `make slipping`; `--copy emails.toml` for the business's own words; `--mapping` when the sync
uses a mapping file; `--no-opt-out-column` with CSV files. The files hold names, numbers and addresses, so they stay in
the git-ignored out folder, and the next run replaces them. Printed lines hold counts only. Exits 1 when refused.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import os
import re
import sqlite3
import sys
import tomllib
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm, outbound
from gtm_stack import email_sending as mail
from gtm_stack.cli import crm_import, missed_revenue, outbound_run, outbound_send, page_view, run_health, slipping
from gtm_stack.core import days
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import csv_files, csv_send, sync
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.email_sending import suppression as sup
from gtm_stack.outbound import by_hand, humanizer, monthly
from gtm_stack.quality import review_lists
from gtm_stack.revenue import listed, win_back
from gtm_stack.revenue import slipping as rules
from gtm_stack.revenue.win_back import CALL, CHECK, NO, READY, STATUSES, Case

ROOT = Path(__file__).resolve().parents[3]
FOLDER, LIST, PAGE = "win-back", "win_back.csv", "win_back.html"
HALVES = (f"{LIST}.partial", f"{PAGE}.partial")
RIGHT, OK = "Right Record", "OK To Contact"  # the two columns a person fills in
HEADER = ("Status", "Customer", "What Happened", "Amount", "Currency", "Why It Is Here", "Last Order", "Contact",
          "Job Title", "Why This Person", "Email", "Phone", "Account Owner", "CRM Company", "CRM Record", "Open It",
          "Check First", "It May Be", RIGHT, OK, "Subject", "Email Text", "Case")  # fmt: skip
REST = timedelta(days=90)  # no win-back email this soon after any other email to the same address
FRESH = timedelta(hours=24)  # for sending: the copy of the CRM may be no older
NOBODY = "nobody"
CHANGED = "their address in the CRM changed since the last read, so sync again"
ABOUT = {READY: "Read each one, then send them with ARGS=\"--send\", or copy the text into your own mailbox.",
         CALL: "The CRM has no address that may be emailed, but it has a number.",
         CHECK: "Something here may be wrong, so there is no email yet. Settle it first.",
         NO: "They asked to be left alone. They are here so that nobody calls them by mistake."}  # fmt: skip
STYLE = """.who{border-top:1px solid #d5dbe1;padding:10px 0}.who p{margin:3px 0}.who b{font-size:1.05em}
details{margin:6px 0}pre{white-space:pre-wrap;font:inherit;background:#f4f6f8;padding:10px;margin:6px 0}"""


Emails = Mapping[str, tuple[str, str]]  # the subject and body for each kind of customer


class Refused(RuntimeError):
    """The list can't be made safely; the message says what to do."""


def load_copy(path: Path) -> Emails:
    """The business's own emails: `[stopped]` and `[less]`, each with a subject and a body."""
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        emails = {k: (doc[k]["subject"].strip(), doc[k]["body"].strip()) for k in win_back.EMAILS}
        kept = tuple(w.strip() for w in doc.get("wording_ok", []))
    except OSError:
        raise Refused(f"{path.name} can't be read (is the path right?)") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise Refused(f"{path.name} is not valid TOML") from None
    except (KeyError, TypeError, AttributeError):
        raise Refused(f"{path.name} needs a [stopped] and a [less] table, each with a subject and a body") from None
    for kind, (subject, body) in emails.items():
        if not subject or "\n" in subject or not body:
            raise Refused(f"{path.name}: the subject of [{kind}] must be one line, and neither may be empty")
        text = f"{subject}\n{body}"
        left = re.sub("|".join(rf"\{{{f}\}}" for f in win_back.FILLED), "", text)
        if "{" in left or "}" in left:
            raise Refused(f"{path.name}: [{kind}] has a word in braces this doesn't know; it fills in "
                          + ", ".join(f"{{{f}}}" for f in win_back.FILLED))  # fmt: skip
        if why := humanizer.held((subject, body), kept):
            raise Refused(f"{path.name}: [{kind}]: {why}")
    return emails


@dataclass
class Answers:
    records: dict[str, str] = field(default_factory=dict)  # the company's id in the CRM, by customer
    fine: dict[str, str] = field(default_factory=dict)  # the case somebody said yes to, by customer


def case_id(c: Case) -> str:
    """The same until they order again, or slip in another way: a yes to one is no yes to the next."""
    text = f"{c.slip.customer}|{c.slip.kind}|{c.slip.last}"
    return f"case-{hashlib.sha256(text.encode()).hexdigest()[:10]}"


def read_answers(path: Path, name: str, known: Collection[str]) -> Answers:
    """What a person filled in on a copy of the list. A cell that can't be used is refused by its row."""
    try:
        text = csv_files.decode(path.read_bytes(), path.name)[0]
        # A spreadsheet writes `;` between columns where the comma is the decimal mark.
        comma = max(",;\t", key=text.partition("\n")[0].count)
        rows = list(csv.DictReader(io.StringIO(text, newline=""), delimiter=comma, strict=True))
    except (OSError, csv.Error):
        raise Refused(f"{path.name} can't be read: save it as CSV UTF-8") from None
    need = ("Customer", RIGHT, OK, "Case")
    if not rows or not set(need) <= set(rows[0]):
        raise Refused(f"{path.name} needs the columns {', '.join(need)}, as in a copy of {LIST}")
    out = Answers()
    for n, row in enumerate(rows, 2):
        customer, record, said, case = ((row[k] or "").strip() for k in need)
        if customer[:1] == "'" and customer[1:].lstrip()[:1] in ("=", "+", "-", "@"):
            customer = customer[1:]  # the list's own, so that a spreadsheet doesn't run a name as a formula
        if record:
            record = record if record.startswith(f"{name}:") else f"{name}:{record}"
            if record not in known:
                raise Refused(f"{path.name} row {n}: {RIGHT} is not a company in this copy of {name}")
            if out.records.setdefault(customer, record) != record:
                raise Refused(f"{path.name} row {n}: this customer has two different answers under {RIGHT}")
        if said.lower() not in ("", "yes", "y", "no", "n"):
            raise Refused(f"{path.name} row {n}: {OK} must be yes, no or empty")
        if said.lower() in ("yes", "y"):
            out.fine[customer] = case
    return out


class Office:
    """The CRM as it is now, read for the few people the list puts forward."""

    def __init__(self, args: argparse.Namespace, env: Mapping[str, str], transport: Transport, audit: guard.AuditSink,
                 monitor: Monitor, calls: bool) -> None:  # fmt: skip
        self.name, self.env, self.calls = args.crm, env, calls
        self.wire = transport, audit, monitor
        self.folder = args.out / "crm" / args.crm
        self.no_column = args.no_opt_out_column
        self.fields = fieldmap.load(args.mapping, args.crm) if args.crm != "csv" else None
        self.files = csv_send.everyone(self.folder) if args.crm == "csv" else csv_send.People()

    def people(self, some: Sequence[win_back.Person], tables: csv_send.Tables) -> dict[str, crm.Recipient]:
        """Each person as they are now, by their record's id; one that is gone is left out."""
        if self.name != "csv":
            head = f"{self.name}:"
            found = crm_import.recipients(self.name, self.env, [p.contact_id.removeprefix(head) for p in some],
                                          *self.wire, mapping=self.fields, people=True, calls=self.calls)  # fmt: skip
            return {head + i: r for i, r in found.items()}
        ids = {p.email_hash for p in some}
        asked = csv_send.recipients(self.folder, [c for c in tables["contacts"] if c["email_hash"] in ids],
                                    tables["accounts"], no_column=self.no_column)  # fmt: skip
        no = {crm.hashed_email(r.email) for r in asked.values() if r.opted_out}
        out = {}
        for p in some:
            for r in [self.files.known[i] for i in (p.email_hash, *p.phone_ids) if i in self.files.known][:1]:
                out[p.contact_id] = crm.Recipient(r.email, p.email_hash in no, r.name, r.first, r.phone)
        return out

    def owners(self, ids: Iterable[str]) -> tuple[dict[str, str], str]:
        """The owners' names, and what to do when they can't be read: the list then shows their numbers."""
        head = f"{self.name}:owner:"
        bare = {i: i.removeprefix(head) for i in ids}
        if self.name == "csv":  # the import keeps "Jane Doe" as jane-doe
            return {i: " ".join(w.capitalize() for w in b.split("-")) for i, b in bare.items()}, ""
        try:
            found = crm_import.owners(self.name, self.env, sorted(bare.values()), *self.wire)
        except crm.ImportFailed as err:
            fix = "crm.objects.owners.read" if self.name == "hubspot" else "read access to User"
            return bare, f"the owners' names can't be read, so the list shows their ids ({err}); give the key {fix}"
        return {i: found.get(b, b) for i, b in bare.items()}, ""


def settle(cases: Sequence[Case], book: win_back.Crm, office: Office, conn: sqlite3.Connection, tenant: str,
           tables: csv_send.Tables, fine: Collection[str]) -> dict[str, crm.Recipient]:  # fmt: skip
    """Choose whom to contact, read them as they are now, and choose again wherever that person has said no, left or
    can't be emailed after all. Returns everyone read, by their record's id."""
    known: dict[str, crm.Recipient] = {}
    while True:
        win_back.pick(cases, book, fine)
        some = {c.person.contact_id: c.person for c in cases if c.person and c.person.contact_id not in known}
        if not some:
            return known
        now = office.people(list(some.values()), tables)
        for i, p in some.items():
            r = known[i] = now.get(i, crm.Recipient("", False))
            if i not in now:
                book.left.add(i)
            if p.email_hash and (r.opted_out or (r.email and (
                    sup.blocked(conn, tenant, r.email) or mail.domain_blocked(conn, tenant, r.email)))):  # fmt: skip
                book.f.no_mail.add(p.email_hash)
            if r.no_call:
                book.f.no_calls |= {j for j in (p.email_hash, *p.phone_ids) if j}


def finish(cases: Sequence[Case], known: Mapping[str, crm.Recipient]) -> None:
    """The address must be the one everything was checked for."""
    for c in cases:
        if c.status == READY and c.person and crm.hashed_email(known[c.person.contact_id].email) != c.person.email_hash:
            c.status, c.now = CHECK, [CHANGED]


@dataclass(frozen=True)
class Row:
    """One customer as the files show them."""

    case: Case
    who: crm.Recipient
    owner: str
    link: str
    maybe: tuple[str, ...]
    email: tuple[str, str]  # the subject and the text, or two empty ones

    def cells(self) -> tuple[object, ...]:
        c, s, p = self.case, self.case.slip, self.case.person
        return (c.status, s.customer, slipping.NAMES[s.kind], f"{s.cents / 100:.2f}", s.currency, s.why,
                s.last.isoformat(), self.who.name, p.role if p else "", p.why if p else "", self.who.email,
                self.who.phone, self.owner, c.record, c.company, self.link, "; ".join(c.now), " or ".join(self.maybe),
                "", "", *self.email, case_id(c))  # fmt: skip


def show(cases: Sequence[Case], known: Mapping[str, crm.Recipient], book: win_back.Crm, owners: Mapping[str, str],
         name: str, base: str, us: str, emails: Emails, today: date) -> list[Row]:  # fmt: skip
    """The rows of the list: by what to do, then with the most money first within each kind."""
    out = []
    for c in sorted(cases, key=lambda c: STATUSES.index(c.status)):
        who, p = crm.Recipient("", False), c.person
        if p:
            r = known[p.contact_id]
            who = crm.Recipient(r.email if "email" in p.reach else "", False, r.name, r.first,
                                r.phone if "phone" in p.reach else "")  # fmt: skip
        rid = c.company.removeprefix(f"{name}:")
        link = ("" if not base or not c.company else f"{base}/{rid}" if name == "salesforce" else
                f"https://app.hubspot.com/contacts/{base}/record/0-2/{rid}")  # fmt: skip
        owner = " and ".join(owners[i] for i in c.owners) or (NOBODY if c.company else "")
        email = win_back.write(c, us=us, name=who.first or who.name, today=today,
                               emails=emails) if c.status == READY else ("", "")  # fmt: skip
        maybe = tuple(f"{book.f.companies.name(k)} ({k})" for k in c.maybe)
        out.append(Row(c, who, owner, link, maybe, email))
    return out


def _full(text: str) -> str:
    """`page_view.text` cuts long text; what a person decides by has to be there to the end."""
    return page_view.text(text, len(text))


def _card(r: Row) -> str:
    c, s, p, t = r.case, r.case.slip, r.case.person, page_view.text
    reach = ", ".join(t(x) for x in (r.who.phone, r.who.email) if x)
    lines = [f"<b>{t(s.customer)}</b>: {slipping.NAMES[s.kind].lower()}, "
             f"{html.escape(rules.money(s.cents, s.currency))} {html.escape(s.about)}",
             html.escape(s.why[:1].upper() + s.why[1:] + ".")]  # fmt: skip
    if p:
        title = f", {t(p.role)}" if p.role else ""
        lines.append(f"Contact: {t(r.who.name or 'the CRM has no name')}{title} ({html.escape(p.why)}). {reach}")
    if r.owner:
        record = f', <a href="{html.escape(r.link)}">open the record</a>' if r.link else ""
        lines.append(f"Account owner: {t(r.owner)}{record}")
    if c.now:
        lines.append(f"{'Leave them alone' if c.status == NO else 'Check first'}: {_full('; '.join(c.now))}")
    if r.maybe:
        lines.append(f"It may be: {_full(' or '.join(r.maybe))}")
    email = ("<details><summary>Read the email</summary><pre>"
             f"Subject: {_full(r.email[0])}\n\n{_full(r.email[1])}</pre></details>" if r.email[1] else "")  # fmt: skip
    return f'<div class="who">{"".join(f"<p>{x}</p>" for x in lines)}{email}</div>'


def to_html(rows: Sequence[Row], name: str, *, end: date, read_at: str, warnings: Sequence[str],
            made_up: bool) -> str:  # fmt: skip
    """The page: self-contained, and it loads nothing."""
    title = html.escape(f"{name}: customers to win back")
    said = "".join(f"<li>{page_view.text(w)}</li>" for w in warnings)
    some = {s: [r for r in rows if r.case.status == s] for s in STATUSES}
    tiles = "".join(f'<div class="tile">{s}<b>{len(n):,}</b></div>' for s, n in some.items())
    parts = "".join(
        f"<h2>{s}</h2><p>{html.escape(ABOUT[s])}</p>{''.join(_card(r) for r in n[:slipping.SHOWN])}"
        + (f"<p>And {len(n) - slipping.SHOWN:,} more in {LIST}.</p>" if len(n) > slipping.SHOWN else "")
        for s, n in some.items() if n) or "<p>Nobody is slipping.</p>"  # fmt: skip
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width='
        f'device-width,initial-scale=1"><title>{title}</title><style>{monthly.STYLE}{STYLE}</style></head><body>\n'
        + ('<p class="made-up">Made-up data: these are not real customers.</p>' if made_up else "")
        + (f'<ul class="made-up">{said}</ul>' if said else "")
        + f'<h1>{title}</h1><p class="when">From invoices up to {end}, and the CRM as read on '
        f'{html.escape(days.stamped(read_at))}.</p><div class="tiles">{tiles}</div>\n{parts}\n'
        "<footer><p>Nothing on this page has been sent. The people are chosen by their job title and the last time "
        "somebody talked to them, so ask the account owner when you know better. Every amount is added up from the "
        "invoices, and none of it is money sure to come back.</p></footer>\n</body></html>\n")  # fmt: skip


def _list(args: argparse.Namespace, wanted: rules.Rules, emails: Emails, env: Mapping[str, str],
          wire: tuple[Transport, guard.AuditSink, Monitor], now: datetime, conn: sqlite3.Connection,
          say: Callable[[str], None]) -> list[Row]:  # fmt: skip
    base = missed_revenue.link_base(args.crm, env)
    today = now.astimezone().date()
    book, found, warnings = slipping.look(args, wanted, today)
    data, read_at, calls = missed_revenue.tables(args.out / "crm" / args.crm / "warehouse.db", args.crm, now)
    if args.send and now - sync.when(read_at) > FRESH:
        raise Refused(f"{args.crm} was last read on {days.stamped(read_at)}, and sending needs a copy of the last 24 "
                      "hours; read it again first")  # fmt: skip
    tables: csv_send.Tables = csv_send.stable(data, outbound.in_a_deal) if args.crm == "csv" else data
    office = Office(args, env, *wire, calls)
    people = win_back.Crm(tables, now=now, contacted=listed.contacted(conn, args.tenant), stopped=listed.stopped(conn),
                          phones=calls, closed=office.files.closed)  # fmt: skip
    people.stop(office.files.stopped)
    if args.send and args.crm == "csv":  # so that a no given under another address holds here too, as in outbound-send
        by_hand.know(conn, args.tenant, office.folder, tables["contacts"])
    answers = read_answers(args.answers, args.crm, people.f.companies.rows) if args.answers else Answers()
    cases = win_back.build(found, win_back.ends(book), people, answers.records)
    fine = {c.slip.customer for c in cases if answers.fine.get(c.slip.customer) == case_id(c)}
    known = settle(cases, people, office, conn, args.tenant, tables, fine)
    finish(cases, known)
    owners, trouble = office.owners({i for c in cases for i in c.owners})
    if trouble:
        warnings.append(trouble)
    if not calls:
        warnings.append("no “do not call” field was read for everyone, so nobody is put forward for a call "
                        f"(runbook {missed_revenue.NO_CALLS[args.crm]})")  # fmt: skip
    rows = show(cases, known, people, owners, args.crm, base, args.name, emails, today)
    folder = args.out / FOLDER
    review_lists.save(folder / HALVES[0], HEADER, [r.cells() for r in rows])
    (folder / HALVES[1]).write_text(to_html(rows, args.name, end=found.end, read_at=read_at, warnings=warnings,
                                            made_up=args.made_up), encoding="utf-8")  # fmt: skip
    for half, whole in zip(HALVES, (LIST, PAGE), strict=True):
        (folder / half).replace(folder / whole)
    n = Counter(r.case.status for r in rows)
    say(f"win-back: {len(rows):,} customers who stopped ordering or order less, looked up in {args.crm} as read on "
        f"{days.stamped(read_at)}")  # fmt: skip
    say(f"  email ready: {n[READY]:,}; to call: {n[CALL]:,}; to check first: {n[CHECK]:,}; asked not to be contacted: "
        f"{n[NO]:,}")  # fmt: skip
    if args.answers:
        lapsed = len(answers.fine) - len(fine)
        say(f"  your answers: {len(answers.records):,} records and {len(fine):,} yes used"
            + (f"; {lapsed:,} yes no longer fit, because they ordered again or are off the list" if lapsed else ""))
    for warning in warnings:
        say(f"  WARNING: {warning}")
    say(f"win-back: the list is {folder / LIST}, and the page to read is {folder / PAGE}")
    return rows


def choose(rows: Sequence[Row], mailer: mail.Mailer, args: argparse.Namespace, now: datetime,
           say: Callable[[str], None]) -> list[outbound_send.Email]:  # fmt: skip
    """The emails to put in front of a person: those ready, asked for, and allowed out today."""
    ready = [r for r in rows if r.case.status == READY]
    if missing := {*args.only, *args.skip} - {r.case.slip.customer for r in ready}:
        raise Refused(f"no email is ready for {len(missing)} of the customers in --only or --skip; write the name as "
                      "the list has it")  # fmt: skip
    out: list[outbound_send.Email] = []
    left, room = Counter[str](), max(0, mailer.room())
    for r in ready:
        c, p = r.case, r.case.person
        if not p or c.slip.customer in args.skip or (args.only and c.slip.customer not in args.only):
            continue
        step = {"day": 0, "subject": r.email[0], "body": r.email[1]}
        lead = outbound.Lead(c.company, p.contact_id, p.role, c.owners[0] if c.owners else None, "crm", 0, "",
                             outbound_send.WIN_BACK, (step,))  # fmt: skip
        m = mail.Message(f"win-back.{str(p.email_hash)[:16]}.{c.slip.last:%Y%m%d}", r.who.email, *r.email)
        same = {e.message.to.lower() for e in out}
        why = ("today's sending limit leaves no room for them" if len(out) >= room else
               mailer.check(m, [e.message for e in out])
               or ("this address was emailed in the last 90 days, or is already in this batch"
                   if m.to.lower() in same or mail.emailed_since(mailer.conn, args.tenant, m.to, now - REST) else None))
        if why:
            left[why] += 1
        else:
            out.append(outbound_send.Email(c.company, p.contact_id, m, lead))
    for why, n in left.items():
        say(f"  left out: {n:,}: {why}")
    if mailer.mode != "preview" and by_hand.must_check(mailer.conn, args.tenant, [
            str(crm.hashed_email(e.message.to)) for e in out], now):  # fmt: skip
        raise Refused("some of these people got a LinkedIn note: record who answered there, then run make by-hand "
                      f"TENANT={args.tenant} ARGS=checked (needed every 24 hours)")
    return out


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print, ask: Callable[[str], str] = input,
         interactive: Callable[[], bool] = lambda: sys.stdin.isatty() and sys.stdout.isatty(),
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    slipping.options(ap)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce", "csv"))
    ap.add_argument("--db", type=Path, help="the business's own database (default: <out>/warehouse.db)")
    ap.add_argument("--mapping", type=Path, help="the field mapping `crm-sync` uses")
    ap.add_argument("--answers", type=Path, help=f"a copy of {LIST} with {RIGHT} or {OK} filled in")
    ap.add_argument("--copy", type=Path, help="the business's own emails, as TOML")
    ap.add_argument("--send", action="store_true", help="show each email that is ready, then send them after a yes")
    ap.add_argument("--only", action="append", default=[], metavar="CUSTOMER")
    ap.add_argument("--skip", action="append", default=[], metavar="CUSTOMER")
    ap.add_argument("--no-opt-out-column", action="store_true",
                    help="with --crm csv: nobody in the files that lack an opt-out column ever asked not to be emailed")
    args = ap.parse_args(argv)
    wanted = slipping.chosen(ap, args)
    args.name = " ".join((args.name or "").split())
    if not win_back.READS_WELL.fullmatch(args.name):
        ap.error("--name is the business's name, as its customers know it: it goes into the emails")
    if args.crm == "csv" and args.mapping:
        ap.error("--mapping: a CSV import's own mapping file is used")
    if args.crm != "csv" and args.no_opt_out_column:
        ap.error("--no-opt-out-column goes with --crm csv")
    if (args.only or args.skip) and not args.send:
        ap.error("--only and --skip go with --send")
    env, now = os.environ if env is None else env, clock()
    audit, monitor, ok = guard.ListAudit(), Monitor(), False
    wire = transport or UrllibTransport(), audit, monitor
    folder, crm_folder = args.out / FOLDER, args.out / "crm" / args.crm
    for d in (folder, crm_folder):
        d.mkdir(parents=True, exist_ok=True)
    try:
        with sync.lock(crm_folder / "sync.lock"), sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            briefs.bind(args.out, args.tenant)
            given = [*args.files, *(p for p in (args.answers, args.copy) if p)]
            if any(folder.resolve() in (p.resolve(), *p.resolve().parents) for p in given):
                raise Refused(f"a file you gave is in {folder}, which every run empties; move it out first")
            for name in (LIST, PAGE):
                (folder / name).unlink(missing_ok=True)
            emails = load_copy(args.copy) if args.copy else win_back.EMAILS
            conn = warehouse.connect(args.db or args.out / "warehouse.db")
            try:
                warehouse.migrate(conn)
                rows = _list(args, wanted, emails, env, wire, now, conn, say)
            finally:
                conn.close()
                for name in HALVES:
                    (folder / name).unlink(missing_ok=True)
        ok = _send(args, rows, env, wire, audit, now, say, ask, interactive, clock) if args.send else True
    except (Refused, slipping.Refused, missed_revenue.Refused, outbound_run.Refused, crm.ImportFailed,
            fieldmap.MappingError, ig.IntegrationError, lifecycle.LifecycleError, sync.Busy) as err:  # fmt: skip
        say(f"win-back: refused: {err}")
    except (OSError, sqlite3.Error, warehouse.MigrationError) as err:
        say(f"win-back: refused: unexpected {type(err).__name__}; check the files and the disk, then run it again")
    finally:
        run_health.record(args.out, "win-back", ok=ok, monitor=monitor,
                          refused=sum(1 for r in audit.records if r["decision"] == "deny"))  # fmt: skip
    return 0 if ok else 1


def _send(args: argparse.Namespace, rows: Sequence[Row], env: Mapping[str, str],
          wire: tuple[Transport, guard.AuditSink, Monitor], audit: guard.ListAudit, now: datetime,
          say: Callable[[str], None], ask: Callable[[str], str], interactive: Callable[[], bool],
          clock: Callable[[], datetime]) -> bool:  # fmt: skip
    """Show each email, ask, and send exactly those, as `make outbound-send` does."""
    transport, _, monitor = wire
    conn = warehouse.connect(args.db or args.out / "warehouse.db")

    def mine(line: str) -> None:
        say(line.replace("outbound-send:", "win-back:"))

    try:
        mailer = mail.Mailer(conn, args.tenant, lambda c, **kw: ig.client(
            c, transport=transport, audit=audit, monitor=monitor, env=env, **kw), env=env)  # fmt: skip
        sends = args.out / "outbound" / args.crm / "sends"
        sends.parent.mkdir(parents=True, exist_ok=True)
        with sync.lock(args.out / "outbound" / "send.lock"):  # the limits are read, then spent: one run at a time
            batch = choose(rows, mailer, args, now, say)
            return outbound_send._send(mailer, batch, args.crm, sends, None, audit, now, mine, say, ask, interactive,
                                       clock)  # fmt: skip
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
