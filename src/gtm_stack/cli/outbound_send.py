"""`make outbound-send TENANT=<t> CRM=hubspot|salesforce|csv`: send each planned lead's first email, or with
`--follow-ups` its next one, after a yes.

Reads the latest plan `make outbound-run` made (`out/outbound/<crm>/plan.json`, at most 24 hours old) and checks
each lead against the latest sync (24 hours too): the contact is still on the account, the account has no open or
won deal, and the copy passes its checks. Then it reads each contact's address from the CRM (read-only), leaving out
anyone who opted out of email there (on any record with their address), whose address changed since the sync, or who
was emailed in the last 30 days.
What is left passes every check in `gtm_stack.email_sending` (do-not-email list, pause, daily and per-company limits).

At a terminal it shows each email in full with its recipient, then asks for the number of emails: `yes 3` sends
those 3 and nothing else. In draft mode they land in the sender's Drafts instead. In preview mode, with
`GTM_SENDING_MODE` not live, or with no terminal, nothing is asked or sent. `--only ACCOUNT_ID` (repeatable) keeps
to those accounts: start with one. `--skip ACCOUNT_ID` (repeatable) leaves an account out. Best scores go first.

A message id (account, contact, step) goes out once, ever, so running it again sends only what is left. It stops at
the first send whose outcome is unknown or that the provider refuses for a reason other than the message itself, and
at the second message refused in a row.
Addresses are shown only on the terminal. `out/outbound/<crm>/sends/<time>.json` keeps ids, outcomes, who approved
and the guard's decisions.

`--follow-ups` takes the leads whose first email was sent, in place of the plan, and sends the ones whose next email
is due on its planned day (3, then 7, in GTM Stack's own copy), through the same checks and the same yes. A reply ends
a sequence, so it needs `make integrations ARGS="... replies-checked"` within 24 hours. A draft is never followed up:
nobody knows it was sent. When someone in the batch got a LinkedIn note, LinkedIn must be marked checked within 24
hours too (`make by-hand ... ARGS=checked`), because an answer there ends the emails.

With `CRM=csv` the address and the opt-out come from the CSV files of the last import, read again here: they must not
have changed since (`gtm_stack.crm.csv_send`). Files with no opt-out column are refused, unless a person adds
`--no-opt-out-column` because nobody in them ever asked not to be emailed.

Exits 1 when refused, not approved, or a send did not succeed.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm, outbound
from gtm_stack import email_sending as mail
from gtm_stack.cli import crm_import, outbound_run, run_health
from gtm_stack.cli.outbound_run import Refused
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import csv_send, sync
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data import warehouse
from gtm_stack.outbound import by_hand, humanizer, sequences

ROOT = Path(__file__).resolve().parents[3]
MAX_AGE = timedelta(hours=24)  # for the plan and the sync
ANSWER_WITHIN = timedelta(hours=1)  # an approval left open longer is refused: opt-outs may have come in
WIN_BACK = "win_back"  # the kind of a lead `make win-back` made: a customer, not a prospect
ANSWERED = "the contact replied, or an email to them bounced"
AT_ONCE = 50  # people whose address is read from the CRM at a time: a day's limit comes long before a big list ends
ONE_MESSAGE = ("HTTP 400", "HTTP 422")  # the provider refused this message, not the account: go on with the next


@dataclass(frozen=True)
class Email:
    account_id: str
    contact_id: str
    message: mail.Message
    lead: outbound.Lead
    follow: sequences.Due | None = None  # None for a first email

    @property
    def step(self) -> int:
        return self.follow.step if self.follow else 0


def read_plan(path: Path, name: str, tenant: str, now: datetime,
              files: Callable[[], str], key: str = "leads") -> tuple[list[outbound.Lead], str]:  # fmt: skip
    """The latest plan's leads, best score first, and when it was made (`key`: "by_hand" for
    the ones to contact by hand). A plan is one business's: opt-outs, limits and
    what was already sent are kept per business, so another's plan would get around them."""
    copy = " --copy <your emails file>" if name == "csv" else ""
    again = f"make a new one with `make outbound-run CRM={name} ARGS='--tenant {tenant}{copy}'`"
    try:
        plan = json.loads(path.read_text(encoding="utf-8"))
        made_for, age = (plan["crm"], plan["tenant"]), now - sync.when(plan["made_at"])
        leads = [outbound.Lead(**{f.name: x[f.name] for f in fields(outbound.Lead) if f.name in x})
                 for x in plan[key]]
        if not all(isinstance(i, str) for lead in leads for i in (lead.account_id, lead.contact_id)):
            raise TypeError
        leads.sort(key=lambda lead: (-lead.score, lead.account_id))
    except OSError:
        raise Refused(f"no outbound plan yet: {again}") from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Refused(f"the outbound plan can't be read: {again}") from None
    if made_for != (name, tenant):
        raise Refused(f"the outbound plan is not for {name} and {tenant}: {again}")
    if not timedelta(0) <= age <= MAX_AGE:
        raise Refused(f"the outbound plan is older than 24 hours: {again}")
    if plan.get("files") not in (None, files()):
        raise Refused(f"the CSV files changed since the outbound plan was made from them: {again}")
    return leads, plan["made_at"]


def keep(leads: Sequence[outbound.Lead], only: Sequence[str], without: Sequence[str]) -> list[outbound.Lead]:
    if missing := {*only, *without} - {lead.account_id for lead in leads}:
        raise Refused(f"no lead to send for: {', '.join(sorted(missing))}")
    return [x for x in leads if x.account_id not in without and (not only or x.account_id in only)]


def still_good(leads: Sequence[outbound.Lead], tables: Mapping[str, list[dict[str, Any]]],
               skip: Callable[[outbound.Lead, str], None]) -> dict[str, outbound.Lead]:  # fmt: skip
    """The leads the latest sync still allows, by contact id."""
    accounts = {a["account_id"]: a for a in tables["accounts"] if not a["merged_into"]}
    contacts = {c["contact_id"]: c for c in tables["contacts"]}
    deals = outbound.in_a_deal(tables["opportunities"], tables["accounts"])
    # An old CRM holds one person several times, and only the record they answered from says they opted out. One since
    # deleted still counts: deleting a record is not a yes.
    no_mail = {r["email_hash"] for r in tables["leads"] if r["email_opt_out"] and r["email_hash"]}
    out: dict[str, outbound.Lead] = {}
    for lead in leads:
        account, contact = accounts.get(lead.account_id), contacts.get(lead.contact_id)
        if account is None or contact is None or contact["account_id"] != lead.account_id:
            skip(lead, "the account or contact is no longer in the CRM")
        elif contact["email_hash"] in no_mail:
            skip(lead, "they opted out in the CRM, on one of their records")
        elif lead.account_id in deals:
            skip(lead, "the account has an open or won deal")
        elif not all(c.passed for c in outbound.check_copy(lead, account["name"])):
            skip(lead, "the copy fails its checks")
        else:
            out[lead.contact_id] = lead
    return out


def wording(leads: Mapping[str, outbound.Lead], tables: Mapping[str, list[dict[str, Any]]],
            follow: Mapping[str, sequences.Due], ok: Sequence[str],
            skip: Callable[[outbound.Lead, str], None]) -> dict[str, outbound.Lead]:  # fmt: skip
    """The leads whose next email doesn't sound like AI, by contact id. Checked again here: a follow-up was written when
    its first email went out, maybe before this check or the phrases kept then. `ok`: phrases kept for this run."""
    names, out = {a["account_id"]: a["name"] or "" for a in tables["accounts"]}, {}
    for contact_id, lead in leads.items():
        step = lead.steps[follow[contact_id].step if contact_id in follow else 0]
        if why := humanizer.held((step["subject"], step["body"]), (*lead.wording_ok, *ok, names[lead.account_id])):
            skip(lead, why.replace(humanizer.FIX, 'To send it as it is, add ARGS="--wording-ok \'those words\'"'))
        else:
            out[contact_id] = lead
    return out


def _answered(mailer: mail.Mailer, address: str, d: sequences.Due) -> bool:
    return mail.answered_since(mailer.conn, mailer.connection.tenant, address, d.started_at)


def choose(mailer: mail.Mailer, leads: Mapping[str, outbound.Lead], hashes: Mapping[str, str],
           read: Callable[[list[str]], Mapping[str, crm.Recipient]], follow: Mapping[str, sequences.Due], now: datetime,
           skip: Callable[[outbound.Lead, str], None], *,
           rest: timedelta | None = outbound.TOUCH_COOLDOWN) -> tuple[list[Email], int]:  # fmt: skip
    """The emails to put in front of a person: each lead's first step, or the one due in `follow` (by contact
    id), to the address the CRM holds now, which `read` gives for some contact ids. It stops once today's limit is
    reached, and also returns how many leads were left for another day, unread. `rest`: how long an address gets no new
    first email; None is for good."""
    since = now - rest if rest else datetime(2000, 1, 1, tzinfo=UTC)
    before = "in the last 30 days" if rest else "before"
    out: list[Email] = []
    room, todo = mailer.room(), list[str]()
    for contact_id, lead in leads.items():  # before anyone's address is read: weeks of a list may be behind us
        if mailer.handled(sequences.message_id(lead, follow[contact_id].step if contact_id in follow else 0)):
            skip(lead, mail.HANDLED)
        else:
            todo.append(contact_id)
    if why := mailer.stopped():  # it holds for everyone, so nobody's address is read
        for contact_id in todo:
            skip(leads[contact_id], why)
        return [], 0
    found: dict[str, crm.Recipient] = {}
    for n, contact_id in enumerate(todo):
        if len(out) >= room:
            return out, len(todo) - n
        if n % AT_ONCE == 0:
            found |= read(todo[n:n + AT_ONCE])
        lead, who = leads[contact_id], found.get(contact_id)
        if who is None:
            skip(lead, "the contact has no email address in the CRM")
            continue
        next_up = follow.get(contact_id)
        step = next_up.step if next_up else 0
        m = mail.Message(sequences.message_id(lead, step), who.email, lead.steps[step]["subject"],
                         lead.steps[step]["body"])  # fmt: skip
        if who.opted_out:
            skip(lead, "the contact opted out of email in the CRM")
        elif crm.hashed_email(who.email) != hashes[contact_id]:
            skip(lead, "the contact's address changed since the last sync")
        elif not (next_up or sequences.version_fits(mailer.conn, mailer.connection.tenant, hashes[contact_id], lead)):
            skip(lead, sequences.VERSION_CHANGED)
        elif next_up and mail.email_hash(m.to) != next_up.to_sha256:
            skip(lead, "the contact's address changed since the first email")
        elif next_up and next_up.provider != mailer.connection.provider.name:
            skip(lead, f"the email before it went out through {next_up.provider}, whose replies may not be checked")
        elif next_up and _answered(mailer, m.to, next_up):
            skip(lead, ANSWERED)
        elif (why := mailer.check(m, [e.message for e in out])) is not None:
            skip(lead, why)
        elif ((next_up is None and mail.emailed_since(mailer.conn, mailer.connection.tenant, m.to,
                                                      since))
              or mail.email_hash(m.to) in {mail.email_hash(e.message.to) for e in out}):  # fmt: skip
            skip(lead, f"this address was emailed {before}, or is already in this batch")
        else:
            out.append(Email(lead.account_id, contact_id, m, lead, next_up))
    return out, 0


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print, ask: Callable[[str], str] = input,
         interactive: Callable[[], bool] = lambda: sys.stdin.isatty() and sys.stdout.isatty(),
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce", "csv"))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--db", type=Path, help="the integrations database (default: <out>/warehouse.db)")
    ap.add_argument("--mapping", type=Path, help="the field mapping `crm-sync` uses, when it changes the email field")
    ap.add_argument("--only", action="append", default=[], metavar="ACCOUNT_ID", help="only this account's lead")
    ap.add_argument("--skip", action="append", default=[], metavar="ACCOUNT_ID", help="leave this account's lead out")
    ap.add_argument("--follow-ups", action="store_true", help="send the follow-ups due now, not first emails")
    ap.add_argument("--wording-ok", action="append", default=[], metavar="PHRASE",
                    help="send emails with this phrase though it sounds like AI (once for each phrase)")
    ap.add_argument("--no-opt-out-column", action="store_true",
                    help="with --crm csv: nobody in the files that lack an opt-out column ever asked not to be emailed")
    args = ap.parse_args(argv)
    if args.crm == "csv" and args.mapping:
        ap.error("--mapping: a CSV import's own mapping file is used")
    if args.crm != "csv" and args.no_opt_out_column:
        ap.error("--no-opt-out-column goes with --crm csv")
    env, transport, now = os.environ if env is None else env, transport or UrllibTransport(), clock()
    show = say
    audit, monitor, ok = guard.ListAudit(), Monitor(), False
    folder = args.out / "outbound" / args.crm
    conn = warehouse.connect(args.db or args.out / "warehouse.db")

    def left_out(line: str) -> None:
        say(line.replace("in the CRM", "in the files") if args.crm == "csv" else line)

    left = outbound_run.LeftOut(left_out, lambda lead: outbound_run.who(lead, args.crm))

    try:
        warehouse.migrate(conn)
        tables = outbound_run.live_tables(args.out / "crm" / args.crm / "warehouse.db", args.crm, ("leads",), now=now,
                                          max_age=MAX_AGE)  # fmt: skip
        if args.crm == "csv":
            say = csv_send.naming(say, tables)
        mailer = mail.Mailer(conn, args.tenant, lambda c, **kw: ig.client(
            c, transport=transport, audit=audit, monitor=monitor, env=env, **kw), env=env)  # fmt: skip
        with sync.lock(args.out / "outbound" / "send.lock"):  # the limits are read, then spent: one run at a time
            follow: dict[str, sequences.Due] = {}
            made_at = None
            if args.follow_ups:
                if mailer.mode != "preview" and not mailer.replies_checked():
                    raise Refused("record each reply (`make integrations`, email-event reply), then run "
                                  "replies-checked: a follow-up never goes to someone who answered")
                follow = {d.lead.contact_id: d for d in sequences.due(conn, args.tenant, args.crm, now, left)}
                leads = [d.lead for d in follow.values()]
            else:
                leads, made_at = read_plan(folder / "plan.json", args.crm, args.tenant, now,
                                           lambda: csv_send.fingerprint(args.out / "crm" / "csv"))
            # An account that is no longer due (it replied, say) is as good as skipped.
            without = [a for a in args.skip if not args.follow_ups or a in {x.account_id for x in leads}]
            leads = keep(leads, args.only, without)
            good = wording(still_good(leads, tables, left), tables, follow, args.wording_ok, left)
            hashes = {c["contact_id"]: c["email_hash"] for c in tables["contacts"]}
            if mailer.mode != "preview" and by_hand.must_check(conn, args.tenant, [hashes[i] for i in good], now):
                raise Refused("some of these people got a LinkedIn note: record who answered there, then run make "
                              f"by-hand TENANT={args.tenant} ARGS=checked (needed every 24 hours)")
            prefix = f"{args.crm}:"
            if args.crm == "csv":
                by_hand.know(conn, args.tenant, args.out / "crm" / "csv", tables["contacts"])
                found = csv_send.recipients(
                    args.out / "crm" / "csv", [c for c in tables["contacts"] if c["contact_id"] in good],
                    tables["accounts"], no_column=args.no_opt_out_column)  # fmt: skip
            else:
                fields = fieldmap.load(args.mapping, args.crm)

            def read(some: list[str]) -> Mapping[str, crm.Recipient]:
                if args.crm == "csv":
                    return found
                return {prefix + i: r for i, r in crm_import.recipients(
                    args.crm, env, [i.removeprefix(prefix) for i in some], transport, audit, monitor,
                    mapping=fields).items()}  # fmt: skip

            batch, wait = choose(mailer, good, hashes, read, follow, now, left,
                                 rest=None if args.crm == "csv" else outbound.TOUCH_COOLDOWN)  # fmt: skip
            left.rest()
            if wait:
                say(f"  {wait} more not looked at: today's sending limit leaves no room for them")
            due = "due" if args.follow_ups else "planned"
            say(f"outbound-send: {args.crm}: {len(leads)} {due}, {len(batch)} ready")
            ok = _send(mailer, batch, args.crm, folder / "sends", made_at, audit, now, say, show, ask,
                       interactive, clock)  # fmt: skip
    except (Refused, ig.IntegrationError, crm.ImportFailed, fieldmap.MappingError, sync.Busy) as err:
        say(f"outbound-send: refused: {err}")
    finally:
        conn.close()
        run_health.record(args.out, "outbound-send", ok=ok, monitor=monitor,
                          refused=sum(1 for r in audit.records if r["decision"] == "deny"))  # fmt: skip
    return 0 if ok else 1


def _send(mailer: mail.Mailer, batch: Sequence[Email], name: str, folder: Path, plan_made_at: str | None,
          audit: guard.ListAudit, now: datetime, say: Callable[[str], None], show: Callable[[str], None],
          ask: Callable[[str], str], interactive: Callable[[], bool],
          clock: Callable[[], datetime]) -> bool:  # fmt: skip
    """Show the batch, ask, and send exactly it. True when there was nothing to ask, or every email went out."""
    c, how, n = mailer.connection, mailer.mode, len(batch)
    if not batch:
        say("outbound-send: nothing to send")
        return True
    if not interactive():  # an address belongs on a person's screen, not in a scheduler's log
        say("outbound-send: nothing sent: run it at a terminal to read the emails and approve them")
        return True
    for k, e in enumerate(batch, 1):
        shown = json.loads(mail.preview_text(e.message, c.settings))
        what = f"follow-up, day {e.lead.steps[e.step]['day']}" if e.step else (
            "win-back email" if e.lead.signal_kind == WIN_BACK else "first email")
        test = f", test {e.lead.test} version {e.lead.version}" if e.lead.test else ""
        say(f"\n--- {k} of {n}: {what}, account {e.account_id}, contact {e.contact_id}{test}")
        logo = f"\nLogo beside the signature: {shown['logo']}\n" if shown["logo"] else ""
        show(f"From: {shown['from']}\nTo: {e.message.to}\nSubject: {shown['subject']}\n\n{shown['body']}\n{logo}")
    if how == "preview":
        say(f"outbound-send: nothing sent: {mailer.held() or f'{c.provider.name} is in preview mode'}")
        return True
    what = ("send these, live," if how == "live" else "put these in Drafts") + f" from {c.settings['from']}"
    try:
        answer = ask(f"Type yes {n} to {what} ({n} email{'s' * (n != 1)}): ").strip().lower()
    except EOFError:  # Ctrl-D
        answer = ""
    if answer != f"yes {n}":
        say("outbound-send: not approved; nothing sent")
        return False
    if clock() - now > ANSWER_WITHIN:
        raise Refused("the approval was open for over an hour: run it again")
    who = getpass.getuser()
    mailer.approve = guard.approver(["send" if how == "live" else "create_draft"], n)  # one call per email shown
    done: list[tuple[Email, mail.Outcome]] = []
    try:
        for e in batch:
            if c not in ig.connections(mailer.conn, c.tenant, "email", enabled_only=True):
                say(f"outbound-send: stopped: {c.provider.name} was turned off or changed")
                break
            if e.follow and _answered(mailer, e.message.to, e.follow):  # recorded while the question was open
                done.append((e, mail.Outcome(e.message.message_id, "skipped", ANSWERED)))
                say(f"  skipped: account {e.account_id}: {ANSWERED}")
                continue
            # Kept before the call: from here on the person may have been contacted.
            if not e.step and not sequences.keep_version(mailer.conn, c.tenant, mail.email_hash(e.message.to), e.lead,
                                                         now):  # fmt: skip
                done.append((e, mail.Outcome(e.message.message_id, "skipped", sequences.VERSION_CHANGED)))
                say(f"  skipped: account {e.account_id}: {sequences.VERSION_CHANGED}")
                continue
            # On the record before the call: if this process dies during it, the email may still have gone out.
            done.append((e, mail.Outcome(e.message.message_id, "unknown", "interrupted: may have been sent")))
            out = mailer.send(e.message)
            done[-1] = (e, out)
            if out.status == "sent" and e.step == 0 and len(e.lead.steps) > 1:  # one email has no follow-up
                sequences.start(mailer.conn, c.tenant, name, e.lead, e.message.to, now)
            say(f"  {out.status}: account {e.account_id}" + ("" if out.status in ("sent", "drafted") else
                                                              f": {out.detail}"))  # fmt: skip
            again = len(done) > 1 and done[-2][1].status == "failed"  # two in a row: it isn't about one message
            if out.status in ("unknown", "refused") or (out.status == "failed" and (again or out.detail not in
                                                                                    ONE_MESSAGE)):  # fmt: skip
                say("outbound-send: stopped: " + ("check the sending mailbox: this one may have gone out, and is never "
                                                  "sent again" if out.status == "unknown" else
                                                  "fix the cause, then run it again for the rest"))  # fmt: skip
                break
    finally:  # a crash or Ctrl-C still leaves the record of what went out
        went = sum(o.status in ("sent", "drafted") for _, o in done)
        with mailer.conn:
            ig.log_event(mailer.conn, c.tenant, c.provider.name, "outbound approved",
                         f"{went} of {n} {'sent' if how == 'live' else 'drafted'}, approved by {who}")  # fmt: skip
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{now.strftime('%Y%m%dT%H%M%S%fZ')}.json").write_text(json.dumps(
            {"tenant": c.tenant, "provider": c.provider.name, "mode": how, "plan_made_at": plan_made_at,
             "approved_by": who, "approved": n,
             "emails": [{"account_id": e.account_id, "contact_id": e.contact_id, "message_id": e.message.message_id,
                         "status": o.status, "detail": o.detail} for e, o in done],
             "audit": audit.records}, indent=2) + "\n", encoding="utf-8")  # fmt: skip
    say(f"outbound-send: {went} of {n} {'sent' if how == 'live' else 'put in Drafts'}")
    return went == n


if __name__ == "__main__":
    raise SystemExit(main())
