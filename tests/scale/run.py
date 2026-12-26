"""The parts of GTM Stack that read a whole lead list, against one 40,000-lead CRM from `old_crm`: the size and mess
customers really have.

    make stress-lists SEEDS="1 2 3", or python -m tests.scale.run [--seeds 1 2 3] [--leads 40000] [--only files sending ...]

Each seed is another made-up company. Every part is timed, and its answer is checked against what was planted, by code
that shares nothing with the code under test. A part is wrong when it loses or mixes up a record, contacts someone who
asked to stop, takes over `SLOW` seconds, or buries a person in more than `SCREEN` printed lines. Nothing leaves this
computer: every CRM and mailbox is a fake. Exits 1 when anything is wrong.
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import os
import re
import resource
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import inbound, outbound
from gtm_stack.cli import (
    by_hand,
    crm_import,
    crm_sync,
    crm_watch,
    data_ops,
    inbound_run,
    lead_check,
    missed_revenue,
    outbound_run,
    outbound_send,
    page,
    page_work,
    regular_check,
    regular_state,
    results,
    slipping,
    triggers,
    win_back,
)
from gtm_stack.cli import connect as integrations
from gtm_stack.core.client import Monitor
from gtm_stack.crm import key_check
from gtm_stack.crm_writeback import csv_desk, load_run, worklist
from gtm_stack.data import warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.email_sending import REPLIES_CHECKED, health
from gtm_stack.quality import dedupe
from tests.cli.page_browser import Person as Browser
from tests.cli.test_outbound_send import CONTACTS, ENV, Fake, sent_to
from tests.crm_writeback.load_desk import NAMES, Office
from tests.email_sending import test_mail as tm
from tests.scale import fake_crm, fields, old_crm, old_invoices

LEADS = 40_000  # what a lead list is in every stress test here (the owner's rule, 24 December 2026)
SLOW = 240.0  # seconds for one part; the slowest takes about 45 on an ordinary computer, and CI's can be slower
SCREEN = 1200  # lines printed by one command: 50 first emails of five short paragraphs and why others wait take about 1,100
CONFIRM = 5_000_000  # bytes of one page
EMAIL = "".join(f'[[email]]\nday = {d}\nsubject = "A question for {{account}}"\n'
                'body = "Hi, does {account} fix its own vans?"\n\n' for d in (0, 3, 7))  # fmt: skip
BY_HAND = """[[email]]
day = 0
subject_column = "Subject"
body_column = "Body"

[[email]]
day = 4
subject_column = "Subject 2"
body_column = "Body 2"

[after]
days = 3

[linkedin]
column = "Note"
profile = "LinkedIn Profile"

[phone]
column = "Call Notes"
number = "Phone"
"""
NICKNAME = 100  # one note in this many greets by a nickname, which on a long list is always someone else's first name
AI_TEXT = " Here's the thing: vans break."  # planted in one first email in 40
SF = "https://acme-dev.my.salesforce.com"
Say = Callable[[str], None]


class Mailbox(Fake):
    """A mailbox on the same wire as the CRM."""

    def __init__(self, crm: fake_crm.Crm | None = None) -> None:
        super().__init__()
        self.crm, self.reads = crm, 0

    def send(self, request: Any, timeout: float) -> Any:
        if self.crm and (CONTACTS in request.url or (urlsplit(request.url).hostname or "").endswith(".my.salesforce.com")):
            self.reads += 1
            return self.crm.send(request, timeout)
        return super().send(request, timeout)


class ReadOnly:
    """A CRM whose key only reads, and a mailbox, on one wire. Keeps every call to the CRM that isn't a read."""

    def __init__(self, crm: fake_crm.Crm | None) -> None:
        self.crm, self.box, self.wrote, self.mail = crm, tm.Fake(), list[str](), list[bytes]()

    def send(self, request: Any, timeout: float) -> Any:
        url = urlsplit(request.url)
        if url.path == key_check.KEY_SCOPES:
            return fake_crm.reply({"scopes": [f"crm.objects.{k}.read" for k in ("companies", "contacts", "deals")]})
        if url.path == key_check.OBJECTS:
            may = {"createable": False, "updateable": False, "deletable": False}
            return fake_crm.reply({"sobjects": [{"name": n, **may} for n in key_check.LOOKED_AT]})
        if url.path == "/services/oauth2/token":
            return fake_crm.reply({"access_token": "t", "instance_url": SF})
        if self.crm is None or "googleapis" in request.url:
            if request.url.endswith("/messages/send"):
                self.mail.append(request.body or b"")
            return self.box.send(request, timeout)
        if request.method != "GET" and not url.path.endswith(("/search", "/batch/read")):
            self.wrote.append(f"{request.method} {url.path}")
        return self.crm.send(request, timeout)


class Stopped(Exception):
    """A part that can't go on. What comes after it in the part would only repeat the news."""


class Trial:
    """One made-up company against every part."""

    def __init__(self, seed: int, leads: int, out: Path) -> None:
        self.made, self.out, self.seed, self.leads = old_crm.make(seed, leads), out, seed, leads
        self.wrong: list[str] = []
        self.asked: dict[str, tuple[int, int]] = {}  # rows of a load a person has to answer, and all of them
        self.fixed: dict[str, Counter[str]] = {}  # what the field cleanup found and wrote
        self.later = 0  # duplicates that only the next cleanup would list
        self.times: list[tuple[str, float]] = []
        self.wires: dict[str, fake_crm.Crm] = {}  # each CRM that was read, as it is now
        self.found: dict[str, Counter[str]] = {}  # customers to win back, by what to do about them
        self.made.write(out / "in")
        (out / "emails.toml").write_text(EMAIL, encoding="utf-8")
        self.by_address = {p.email: p for p in self.made.people if p.email}
        self.stopped = {p.email for p in self.made.people if p.no_mail}
        # Companies with an open or won deal, whichever of their records it is on: never cold-emailed.
        self.busy = {self.made.who[d[7]] for d in self.made.tables["deals.csv"][1:] if d[8] == "false" or d[9] == "true"}
        header, *rows = self.made.tables["contacts.csv"]
        self.contacts = [dict(zip(header, r, strict=True)) for r in rows]
        self.reachable = [r for r in self.contacts if re.fullmatch(r"\S+@\S+\.\S+", r["Email"].strip())]

    def need(self, ok: object, promise: str, *seen: object) -> None:
        if not ok:
            self.wrong.append(f"seed {self.seed}: {promise}" + (f": {seen!r}"[:300] if seen else ""))

    def step(self, name: str, work: Callable[[Say], object], *, code: int | None = 0) -> list[str]:
        """Do one thing and time it. `code` is what a command must return."""
        said: list[str] = []
        start = time.monotonic()
        try:
            got: object = work(said.append)
        except Exception as err:
            raise Stopped(f"seed {self.seed}: {name}: stopped: {type(err).__name__}: {err}"[:300]) from err
        self.times.append((name, time.monotonic() - start))
        if code is not None and got != code:
            raise Stopped(f"seed {self.seed}: {name}: stopped: {said[-3:]}"[:300])
        self.need(self.times[-1][1] <= SLOW, f"{name}: takes under {SLOW:.0f} seconds", self.times[-1][1])
        self.need(sum(x.count("\n") + 1 for x in said) <= SCREEN, f"{name}: fits on a screen", sum(x.count("\n") + 1 for x in said))
        return said

    def rows(self, db: Path, table: str) -> list[dict[str, Any]]:
        conn = warehouse.connect(db)
        try:
            return [dict(r) for r in warehouse.rows(conn, table) if r.get("deleted_in_crm_at") is None]
        finally:
            conn.close()

    def mail_on(self, out: Path) -> None:
        conn = warehouse.connect(out / "warehouse.db")
        warehouse.migrate(conn)
        tm.on(conn, "gmail", **tm.LIVE)
        conn.close()

    # --- the parts ---

    def files(self) -> None:
        """The CSV files read, checked for new problems twice, and searched for missed revenue."""
        base, db = ("--crm", "csv", "--out", str(self.out)), self.out / "crm" / "csv" / "warehouse.db"
        read = [*base, "--files", str(self.out / "in")]
        self.step("read the files", lambda say: crm_import.main(read, say=say))
        flat = self.made.tables["expo-leads.csv"][1:]
        self.same_records(db, "csv", len(self.reachable) + len(flat))
        titles = Counter(r["Job Title"].strip() for r in self.reachable) + Counter(r[3] for r in flat)
        titles[""] += titles.pop("n/a", 0)  # what people type for "none"
        self.need(Counter(c["role"] or "" for c in self.rows(db, "contacts")) == titles, "every job title is kept")
        self.missed("csv", base)
        self.step("first check for new problems", lambda say: crm_watch.main(base, say=say))
        self.need(self.new_problems("csv") == set(), "the first check calls nothing new")
        extra = [(str(n), c.name.upper(), f"https://{c.site}") for n, c in enumerate(self.made.companies[:50], 1)]
        with (self.out / "in" / "more.csv").open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([("Record ID", "Company name", "Company Domain Name"), *extra])
        self.step("read them again with 50 new copies", lambda say: crm_import.main(read, say=say))
        self.step("second check for new problems", lambda say: crm_watch.main(base, say=say))
        found = self.new_problems("csv")
        self.need({f"csv:{n}" for n, *_ in extra} <= found, "each new copy of a company is noticed", len(found))
        self.need(len(found) <= 2 * len(extra), "and nothing old is called new", len(found))
        (self.out / "in" / "more.csv").unlink()
        self.step("read them once more", lambda say: crm_import.main(read, say=say))

    def same_records(self, db: Path, crm: str, contacts: int) -> None:
        got = {t: len(self.rows(db, t)) for t in ("accounts", "contacts", "opportunities")}
        want = {"accounts": len(self.made.tables["companies.csv"]) - 1, "contacts": contacts,
                "opportunities": len(self.made.tables["deals.csv"]) - 1}  # fmt: skip
        self.need(got == want, f"{crm}: every company, person and deal is read", got, want)

    def new_problems(self, crm: str) -> set[str]:
        with (self.out / "crm" / crm / "new_problems.csv").open(encoding="utf-8-sig", newline="") as f:
            return {r["record_id"] for r in csv.DictReader(f)}

    def missed(self, crm: str, base: Sequence[str]) -> None:
        self.step(f"{crm}: missed revenue", lambda say: missed_revenue.main(["--tenant", "acme", *base], say=say))
        db = self.out / "crm" / crm / "warehouse.db"
        with (self.out / "crm" / crm / "missed_revenue.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.need(rows, f"{crm}: missed revenue finds something")
        reach = {r["Record"]: r["Reach By"] for r in rows}
        # HubSpot has no standard field for "do not call", and the run says so.
        calls = {email_hash(p.email) for p in self.made.people if p.no_calls} if crm != "hubspot" else set()
        mail = {email_hash(a) for a in self.stopped}
        for r in self.rows(db, "leads"):
            how = reach.get(r["lead_id"], "")
            self.need(not ((r["email_hash"] in mail and "email" in how) or (r["email_hash"] in calls and "phone" in how)),
                      f"{crm}: nobody is to be reached the way they said no to", r["lead_id"], how)  # fmt: skip
        worth = {d["opp_id"]: d["amount"] for d in self.rows(db, "opportunities")}
        off = [r for r in rows if r["Value"] and str(worth.get(r["Record"])) != r["Value"]]
        self.need(not off, f"{crm}: each deal is worth what its record says", off[:1])
        self.results_screen(crm, [r for r in rows if not r["Check First"]])

    def results_screen(self, crm: str, ready: Sequence[dict[str, str]]) -> None:
        """What the page says was found is what is on the call list."""
        me = Browser(page.App(page_work.Work("acme", self.out, self.out / "warehouse.db", {})))
        got = b""

        def show(_: Say) -> None:
            nonlocal got
            got = me.get("/results").body

        self.step(f"{crm}: results screen", show, code=None)
        text = html.unescape(got.decode()).split(f"Results: {page_work.NAMES[crm]}")[-1].split("Month by month")[0]
        for label, why in (("Lost deals worth another try", "Lost, worth another try"), ("Open deals gone quiet",
                           "Deal gone quiet"), ("Leads nobody followed up with", "Lead nobody followed up with")):  # fmt: skip
            on = [r for r in ready if r["Why It Is Here"] == why]
            sums = Counter[str]()
            for r in on:
                sums[r["Currency"] or "USD"] += int(r["Value"] or 0)
            tile = text.split(f"{label}<b>")[-1].split("</div>")[0]
            self.need(tile.startswith(f"{len(on):,}</b>") and all(f"{n:,}" in tile for n in sums.values() if n),
                      f"{crm}: the results screen says what the call list says", label, len(on), sums, tile)

    def cleanup(self) -> None:
        """Every duplicate in the files found, and clean copies that lose nobody."""
        db = self.out / "warehouse.db"

        def desk(work: Callable[[csv_desk.CsvDesk], object]) -> Callable[[Say], object]:
            def run(_: Say) -> object:
                with csv_desk.opened("acme", db=db, out=self.out) as d:
                    return work(d)
            return run

        def answer(d: csv_desk.CsvDesk) -> None:
            self.duplicates([p for p in d.proposals() if p.kind == "merge"])
            d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if p.suggestion == "merge"})

        def apply(d: csv_desk.CsvDesk) -> None:
            asked = d.confirmation(run[0])
            d.apply(run[0], name=asked.approver or "Ana Diaz", phrase=asked.phrase, digest=asked.digest, user="ana")

        run: list[str] = []
        self.step("list the duplicates", desk(lambda d: d.make_lists()), code=None)
        self.step("answer them", desk(answer), code=None)
        self.step("plan the clean files", desk(lambda d: run.append(d.plan().run_id)), code=None)
        self.step("write the clean files", desk(apply), code=None)
        self.nobody_lost(self.out / "cleanup" / "acme" / "csv" / "runs" / run[0] / "clean")

    def duplicates(self, found: Iterable[worklist.Proposal]) -> None:
        who, one = {f"csv:{i}": p for i, p in self.made.who.items()}, dict[str, str]()

        def root(i: str) -> str:
            while one.get(i, i) != i:
                i = one[i]
            return i

        ids = {f"csv:{file}-row-{n}": f"csv:{row[0]}" for file in ("companies", "contacts")
               for n, row in enumerate(self.made.tables[f"{file}.csv"][1:], 2)}  # fmt: skip

        def name(i: str) -> str:
            return ids.get(i, i)

        for p in found:
            if p.record == "deal":
                continue
            a, b = p.record_id, p.merge_record_id
            one[root(name(a))] = root(name(b))
            self.need(p.suggestion != "merge" or who[a] == who[b], "a merge called safe joins one company or person", a, b)
        # Copies whose own ids differ are left for a person, on a list beside the first.
        with (self.out / "cleanup" / "acme" / "csv" / "look-alikes.csv").open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if r["record"] != "deal":
                    a, b = (name(f"csv:{r[x].removeprefix('csv:')}") for x in ("one", "other"))
                    one[root(a)] = root(b)
        same: dict[str, list[str]] = defaultdict(list)
        for c in self.made.companies:
            same[c.id] = [f"csv:{i}" for i in (c.id, *c.copies)]
        for r in self.reachable:
            same[f"person {self.made.who[r['Record ID']]}"].append(f"csv:{r['Record ID']}")
        groups = [(ids, len({root(i) for i in ids})) for ids in same.values() if len(ids) > 1]
        never = [ids for ids, left in groups if left == len(ids)]
        self.need(not never, "every company and person with a planted duplicate is on a list", len(never), never[:2])
        # Of three rows for one person where two disagree, the cleanup asks about one pair and leaves the third for the
        # next cleanup, when the first two are one row (`twins._best`).
        self.later = sum(left - 1 for _, left in groups)
        self.need(self.later <= len(groups) / 20, "few duplicates wait for the next cleanup", self.later, len(groups))

    def nobody_lost(self, clean: Path) -> None:
        def table(name: str) -> list[dict[str, str]]:
            with (clean / name).open(encoding="utf-8-sig", newline="") as f:
                return list(csv.DictReader(f))

        contacts, flat = table("contacts.csv"), table("expo-leads.csv")
        left = {r["Email"].strip().lower() for r in (*contacts, *flat)}
        self.need(self.made.addresses <= left, "every person is still in the clean files", len(self.made.addresses - left))
        no = {r["Email"].strip().lower() for r in contacts if r["Unsubscribed from all email"].lower() not in ("", "false")}
        no |= {r["Email"].strip().lower() for r in flat if r["Unsubscribed"].lower() != "no"}
        self.need(self.stopped <= no, "every opt-out is still in the clean files", len(self.stopped - no))
        deals = {r[1] for r in self.made.tables["deals.csv"][1:]}
        self.need(deals == {r["Deal Name"] for r in table("deals.csv")}, "every deal is still in the clean files")

    def outreach(self) -> None:
        """A plan for the whole list, and one day of it sent."""
        base = ["--tenant", "acme", "--crm", "csv", "--out", str(self.out)]
        self.mail_on(self.out)
        copy = ["--copy", str(self.out / "emails.toml"), "--allow-stale"]
        self.step("plan the outreach", lambda say: outbound_run.main([*base, *copy], say=say))
        box = Mailbox()
        for day in ("send a day's emails", "try for more the same day"):
            self.step(day, lambda say: outbound_send.main(base, env=ENV, transport=box, say=say, ask=yes,
                                                          interactive=lambda: True))  # fmt: skip
        self.sent(sent_to(box))

    def sent(self, to: Sequence[str]) -> None:
        self.need(len(to) == 50, "a day's limit is sent and no more", len(to))
        self.need(len({x.lower() for x in to}) == len(to), "nobody is emailed twice")
        self.need(not self.stopped & {x.strip().lower() for x in to}, "nobody who opted out is emailed")
        sold = [x for x in to if (p := self.by_address.get(x.strip().lower())) and p.company.id in self.busy]
        self.need(not sold, "nobody at a customer or an open deal is emailed", len(sold))
        most = max(Counter(x.rsplit("@", 1)[1].lower() for x in to).values(), default=0)
        self.need(most <= 3, "at most three people at one company in a day", most)

    def hand(self) -> None:
        """Every lead with their own emails, LinkedIn note and call notes."""
        out = self.out / "hand"
        out.mkdir()
        (out / "emails.toml").write_text(BY_HAND, encoding="utf-8")
        people, rows = [p for p in self.made.people if p.email], []
        for n, p in enumerate(people):
            first, name = p.name[0], " ".join(p.name)
            hi = "Bo" if n % NICKNAME == 1 and first != "Bo" else first
            rows.append((p.company.name, p.company.site, p.email, "yes" if p.no_mail else "no", name, f"{p.company.name} vans",
                         f"Hi {first}, who fixes the vans at {p.company.name}?{AI_TEXT if n % 40 == 0 else ''}", "Vans", f"Hi {first}, any thoughts?",
                         f"Hi {hi}, how do you keep the vans running?",
                         f"https://www.linkedin.com/in/{'-'.join(old_crm.plain(x) for x in name.split())}-{n}/",
                         f"Ask {first} about vans.", f"({201 + n % 700}) 555-01{n // 700 % 100:02}"))  # fmt: skip
        with (out / "leads.csv").open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([("Company", "Website", "Email", "Unsubscribed", "Contact Name", "Subject", "Body",
                                      "Subject 2", "Body 2", "Note", "LinkedIn Profile", "Call Notes", "Phone"), *rows])  # fmt: skip
        base, copy = ["--tenant", "acme", "--out", str(out)], ["--copy", str(out / "emails.toml")]
        self.step("read leads with their own texts", lambda say: crm_import.main(
            ["--crm", "csv", "--out", str(out), "--files", str(out / "leads.csv")], say=say))  # fmt: skip
        said = "\n".join(self.step("plan with their own texts", lambda say: outbound_run.main(
            [*base, "--crm", "csv", *copy, "--allow-stale"], say=say)))  # fmt: skip
        self.need('it sounds like AI: "here\'s the thing"' in said, "emails that sound like AI are held", said[:200])
        plan = json.loads((out / "outbound" / "csv" / "plan.json").read_text(encoding="utf-8"))
        kept = sum(AI_TEXT in x["steps"][0]["body"] for x in plan["by_hand"])
        self.need(kept, "their notes and calls stay on the list")
        text = "\n".join(self.step("list today's notes and calls", lambda say: by_hand.main(
            [*base, "list", *copy], env={"GTM_CALLS_MODE": "live"}, say=say, interactive=lambda: True)))  # fmt: skip
        self.need("20 LinkedIn notes to send, 50 calls to make" in text, "a day of notes and calls is listed", text[:200])
        self.need("a column probably slid" not in text, "a few nicknames don't stop the whole list")
        listed = set(re.findall(r"Email \(for the log\): (\S+)", text))
        self.need(listed and not listed & self.stopped, "nobody who opted out is on the notes or call list")

    def paid(self) -> None:
        """Which leads are worth paying to look up, with one in ten gone from the company."""
        people = [p for p in self.made.people if p.email]
        first = {(p.company.name, p.name): p for p in reversed(people)}
        gone = {p.id for n, p in enumerate(first.values()) if n % 10 == 0}
        lead = ("Account", "Website", "Contact Name", "Contact Title", "Contact LinkedIn URL", "Work Email", "Phone")
        seen = ("Account", "Contact Name", "Source", "Source URL", "Checked On", "Name Seen", "Company Seen",
                "Company Website Seen", "Title Seen", "Still There", "Started On")  # fmt: skip
        today, leads, proof = datetime.now(UTC).strftime("%Y-%m-%d"), [lead], [seen]
        for n, p in enumerate(people):
            name = " ".join(p.name)
            url = f"https://www.linkedin.com/in/{'-'.join(old_crm.plain(x) for x in name.split())}-{n}/"
            leads.append((p.company.name, p.company.site, name, p.title, url, "", ""))
            if first[p.company.name, p.name] is p:
                proof.append((p.company.name, name, "LinkedIn profile", url, today, name, p.company.name, p.company.site,
                              p.title, "no" if p.id in gone else "yes", "2024-03"))  # fmt: skip
        for file, rows in (("paid-leads.csv", leads), ("paid-proof.csv", proof)):
            with (self.out / file).open("w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(rows)
        self.step("check leads before paying", lambda say: lead_check.main(
            ["--out", str(self.out), "--leads", str(self.out / "paid-leads.csv"), "--proof",
             str(self.out / "paid-proof.csv"), "--price", "email=0.02"], say=say))  # fmt: skip
        with (self.out / "lead-check" / "buy-list.csv").open(encoding="utf-8-sig", newline="") as f:
            got = {(r["Account"], r["Contact Name"]) for r in csv.DictReader(f)}
        named = {old_crm.plain("".join(p.name)) for p in people}
        want = {(c, " ".join(n)) for (c, n), p in first.items() if p.id not in gone}
        self.need(named and got <= want, "nobody who left is bought", len(got - want))
        self.need(len(got) >= 0.97 * len(want), "and the good leads pass", len(got), len(want))

    def changed(self) -> None:
        """What was seen at as many companies as there are leads: who to contact first, with traps for each rule."""
        today = datetime.now(UTC).date()

        def ago(days: int) -> str:
            return (today - timedelta(days=days)).isoformat()

        bought, leader = "bought a company", "new leader"
        # What was seen, as (trigger, days ago, who, how many websites), and whether they are to be contacted.
        cases: list[tuple[list[tuple[str, int, str, int]], str]] = [
            ([(bought, 90, "", 2)], "Check first"), ([(bought, 90, "", 2), (leader, 30, "", 2)], "Contact first"),
            ([(bought, 90, "", 2), ("sales job open", 80, "", 2)], "Check first"),
            ([(leader, 9, "", 2), ("rep left", 80, "Mesa", 2), ("rep left", 70, "Yuma", 2)], "Contact first"),
            ([(bought, 30, "", 2), ("new branch", 5, "", 2)], "Contact first"),
            ([(bought, 30, "", 2), ("rep left", 5, "Mesa", 2)], "Check first"),
            ([(leader, 200, "", 2), ("new branch", 5, "", 1)], "Contact first"),
            ([(leader, 20, "", 2), ("hiring a sales leader", 5, "", 2)], "Contact first"),
            ([("new branch", 20, "", 2), ("hiring a sales leader", 5, "", 2)], "Check first"),
            ([(bought, 400, "", 2), (leader, 380, "", 2)], "Wait"), ([("sales job open", 90, "", 2)], "Wait"),
            ([("new branch", 90, "", 2)], "Wait"), ([(leader, 90, "", 2), (leader, 80, "b", 2)], "Check first"),
            ([(bought, 0, "", 2), (leader, 30, "", 2)], "Check first"), ([("none", 0, "", 1)], "Wait")]
        rows, want = [("Account", "Website", "Trigger", "Happened On", "Seen On", "Source URL", "What We Saw", "Who")], {}
        for n in range(max(1, self.leads)):
            seen, group = cases[n % len(cases)]
            site = f"firm{n}.example"
            want[site] = group
            for m, (kind, days, who, sites) in enumerate(seen):
                rows += [(f"Firm {n}, Inc.", f"https://www.{site}/", kind, ago(days) if days else "", ago(1),
                          f"https://news{s}.example/{n}/{m}", "Seen on the page.", who) for s in range(sites)]  # fmt: skip
        with (self.out / "seen.csv").open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(rows)
        base = ["--tenant", "acme", "--out", str(self.out)]
        add = [*base, "--add", str(self.out / "seen.csv")]
        for name in ("rank what changed at every company", "add the same file again"):
            self.step(name, lambda say: triggers.main(add, say=say))
            with (self.out / "triggers" / "contact-first.csv").open(encoding="utf-8-sig", newline="") as f:
                got = {r["Website"]: r["Group"] for r in csv.DictReader(f)}
            off = [(site, group, got.get(site)) for site, group in want.items() if got.get(site) != group]
            self.need(not off and len(got) == len(want), f"{name}: each company is in its group", len(off), off[:2])
        self.need((self.out / "triggers" / "contact-first.html").stat().st_size < CONFIRM, "the trigger page opens")
        self.step("contact one", lambda say: triggers.main([*base, "--contacted", "firm1.example"], say=say))

    def hubspot(self) -> None:
        crm = fake_crm.HubSpot(self.made)
        self.synced("hubspot", crm, {"HUBSPOT_TOKEN": "t"}, len(self.reachable))
        self.send_all("hubspot", crm, {})
        self.weeks_later(crm)

    def send_all(self, name: str, crm: fake_crm.Crm, env: dict[str, str]) -> None:
        """A plan for everyone in the CRM, and one day of it sent."""
        db, now = self.out / "crm" / name / "warehouse.db", datetime.now(UTC)
        names = {a["account_id"]: a["name"] or "" for a in self.rows(db, "accounts")}
        leads, no = [], {email_hash(a) for a in self.stopped}
        for c in self.rows(db, "contacts"):
            steps = outbound.write_sequence({"account": names.get(c["account_id"], ""), "kind": "funding", "role": "VP Sales"})["steps"]
            leads.append({"account_id": c["account_id"], "contact_id": c["contact_id"], "role": "VP Sales", "owner_id": None,
                          "owner_source": "unassigned",
                          "score": 90 if c["email_hash"] in no else 80,  # first in line, on every record they have
                          "signal_id": c["contact_id"], "signal_kind": "funding",
                          "steps": steps, "signal_seen_at": "x"})  # fmt: skip
        plan = self.out / "outbound" / name / "plan.json"
        plan.parent.mkdir(parents=True)
        plan.write_text(json.dumps({"crm": name, "tenant": "acme", "made_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                    "leads": leads}), encoding="utf-8")  # fmt: skip
        box = Mailbox(crm)
        out = self.out / f"{name}-mail"
        out.mkdir()
        self.mail_on(out)
        self.step(f"{name}: send a day's emails", lambda say: outbound_send.main(
            ["--tenant", "acme", "--crm", name, "--out", str(self.out), "--db", str(out / "warehouse.db")],
            env={**ENV, **env}, transport=box, say=say, ask=yes, interactive=lambda: True))  # fmt: skip
        self.sent(sent_to(box))
        self.need(box.reads <= 200, f"{name}: only the day's addresses are read, not the whole list's", box.reads)

    def weeks_later(self, crm: fake_crm.Crm) -> None:
        """The whole list got its first email five days ago, one in ten answered, and the follow-ups are due."""
        db, now = self.out / "hubspot-mail" / "warehouse.db", datetime.now(UTC)
        then = (now - timedelta(days=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hashes = {c["contact_id"]: c["email_hash"] for c in self.rows(self.out / "crm" / "hubspot" / "warehouse.db", "contacts")}
        leads = json.loads((self.out / "outbound" / "hubspot" / "plan.json").read_text(encoding="utf-8"))["leads"]
        answered = {h for h in hashes.values() if int(h[:8], 16) % 10 == 0}
        conn = warehouse.connect(db)
        with conn:
            conn.executemany(
                "INSERT OR IGNORE INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                "('acme', ?, 'gmail', ?, 'live', ?, 'sent')",
                [(f"{x['account_id']}.{x['contact_id']}.{x['steps'][0]['day']}", then, hashes[x["contact_id"]]) for x in leads])
            conn.executemany(
                "INSERT OR IGNORE INTO email_sequences (tenant, crm, account_id, contact_id, to_sha256, started_at, lead) "
                "VALUES ('acme', 'hubspot', ?, ?, ?, ?, ?)",
                [(x["account_id"], x["contact_id"], hashes[x["contact_id"]], then,
                  json.dumps({k: v for k, v in x.items() if k != "signal_seen_at"})) for x in leads])
            conn.execute("UPDATE email_sends SET at = ?", (then,))
            conn.execute("UPDATE email_sequences SET started_at = ?", (then,))
        for h in sorted(answered):
            health.record(conn, "acme", "gmail", "reply", digest=h, at=now)
        with conn:
            ig.log_event(conn, "acme", "gmail", REPLIES_CHECKED)
        conn.close()
        box, base = Mailbox(crm), ["--tenant", "acme", "--crm", "hubspot", "--out", str(self.out)]
        text = "\n".join(self.step("hubspot: send a day's follow-ups", lambda say: outbound_send.main(
            [*base, "--db", str(db), "--follow-ups"], env=ENV, transport=box, say=say, ask=yes, interactive=lambda: True)))
        self.sent(sent_to(box))
        self.need(text.count("follow-up, day") == 50, "every one of them is a follow-up", text.count("follow-up, day"))
        self.need(not answered & {email_hash(x) for x in sent_to(box)}, "nobody who answered gets a follow-up")
        self.step("list what was sent", lambda say: integrations.run(["--db", str(db), "--tenant", "acme", "sends"], say=say))
        self.step("hubspot: the month's results", lambda say: results.main(base, say=say))

    def salesforce(self) -> None:
        env = {"SALESFORCE_INSTANCE_URL": "https://acme-dev.my.salesforce.com", "SALESFORCE_ACCESS_TOKEN": "t"}
        crm = fake_crm.Salesforce(self.made)
        self.synced("salesforce", crm, env, len(self.reachable))
        self.send_all("salesforce", crm, env)

    def synced(self, name: str, crm: fake_crm.Crm, env: dict[str, str], contacts: int) -> None:
        """Read whole, then only what changed, then whole again after some records were deleted."""
        base, db = ("--crm", name, "--out", str(self.out)), self.out / "crm" / name / "warehouse.db"

        def sync(*args: str) -> Callable[[Say], object]:
            return lambda say: crm_sync.main([*base, *args], env=env, transport=crm, say=say, sleep=lambda s: None)

        self.step(f"{name}: read it all", sync())
        self.same_records(db, name, contacts)
        full, crm.calls = crm.calls, 0
        changed = self.reachable[::10]
        for r in changed:
            crm.put("contacts", {**r, "Job Title": "Chief of Vans"}, datetime.now(UTC))
        self.step(f"{name}: read what changed", sync())
        roles = Counter(c["role"] for c in self.rows(db, "contacts"))
        self.need(roles["Chief of Vans"] == len(changed), f"{name}: every change is read", roles["Chief of Vans"], len(changed))
        self.need(crm.calls <= full / 2 + 10, f"{name}: and not much else", crm.calls, full)
        for i in list(crm.rows["contacts"])[:: max(20, len(crm.rows["contacts"]) // 300)]:
            del crm.rows["contacts"][i]
        self.step(f"{name}: read it all again after deletions", sync("--mode", "full"))
        live = {c["contact_id"].split(":", 1)[1] for c in self.rows(db, "contacts")}
        self.need(live <= set(crm.rows["contacts"]), f"{name}: deleted people are gone from our copy")
        self.wires[name] = crm
        self.missed(name, base)
        self.step(f"{name}: check for new problems", lambda say: crm_watch.main(base, say=say))

    def sign_ups(self) -> None:
        """Everyone on the list signs up at once, against the copy of HubSpot."""
        now, export = datetime.now(UTC), self.out / "form.csv"
        rows = [(n, (now - timedelta(minutes=n % 9000)).strftime("%Y-%m-%dT%H:%M:%SZ"), p.email,
                 "What does pricing look like for 200 seats?") for n, p in enumerate(self.by_address.values())]  # fmt: skip
        with export.open("w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([("id", "submitted_at", "email", "message"), *rows])
        self.step("route the sign-ups", lambda say: inbound_run.main(
            ["--crm", "hubspot", "--out", str(self.out), "--tenant", "acme", "--csv", str(export), "--id-column", "id",
             "--sdr", "hubspot-owner-7"], env=ENV, transport=Mailbox(), say=say, timer=inbound.SimClock()))  # fmt: skip
        plan = json.loads((self.out / "inbound" / "hubspot" / "plan.json").read_text(encoding="utf-8"))
        self.need(len({x["submission_id"] for x in plan["leads"]}) + sum(plan["counts"].get(k, 0) for k in ("spam", "duplicate"))
                  >= 0.95 * len(rows), "every sign-up reaches a rep", plan["counts"], len(rows))  # fmt: skip

    def opt_outs(self) -> None:
        """The mail provider's own lists, which hold years of people who asked to stop."""
        everyone = [{"email": p.email, "created": 1_600_000_000 + n} for n, p in enumerate(self.made.people) if p.email]
        everyone += [{"email": f"old{n}@past.example", "created": 1_500_000_000 + n}
                     for n in range(max(0, int(1.2 * len(everyone)) - len(everyone)))]  # fmt: skip
        out = self.out / "opt-outs"
        out.mkdir()
        conn = warehouse.connect(out / "warehouse.db")
        warehouse.migrate(conn)
        tm.on(conn, "sendgrid", **tm.LIVE)

        class Lists:
            def send(self, request: Any, timeout: float) -> Any:
                q = {k: int(v) for k, v in re.findall(r"(limit|offset)=(\d+)", request.url)}
                rows = everyone if "/unsubscribes" in request.url else []
                return fake_crm.reply(rows[q["offset"] : q["offset"] + q["limit"]])

        def client(c: ig.Connection, **more: Any) -> Any:
            return ig.client(c, transport=Lists(), audit=guard.ListAudit(), monitor=Monitor(), env=tm.ENV,
                             sleep=lambda s: None, **more)  # fmt: skip

        for name in ("read the opt-out lists", "read them again the next day"):
            self.step(name, lambda _: health.sync(conn, "acme", client), code=None)
        kept = conn.execute("SELECT COUNT(*) FROM email_suppressions").fetchone()[0]
        conn.close()
        self.need(kept == len({x["email"] for x in everyone}), "everyone on the lists is on ours", kept, len(everyone))

    def page(self) -> None:
        """The page with buttons, by someone who only uses a browser."""
        out = self.out / "page"
        out.mkdir()
        work = page_work.Work("acme", out, out / "warehouse.db", {})
        me = Browser(page.App(work))

        def done(_: Say) -> None:
            while work.running():
                time.sleep(0.05)
            self.need(not work.bad, "the page finishes its work", work.said)

        def show(name: str, target: str) -> None:
            def get(_: Say) -> None:
                r = me.get(target)
                self.need(r.status == 200 and len(r.body) < CONFIRM, f"{name}: opens", r.status, len(r.body))

            self.step(name, get, code=None)

        work.read_files(self.out / "in", dates="", end_follow_ups=False)
        self.step("page: read the files", done, code=None)
        show("page: first screen", "/")
        folder = work.folder("csv")
        worklist.answer(folder, {p.id: worklist.Answer("yes") for p in worklist.proposals(folder) if p.suggestion == "merge"})
        work.get_ready("csv")
        self.step("page: get ready", done, code=None)
        show("page: last question", "/confirm")

    def loads(self) -> None:
        """The same files loaded into a HubSpot and a Salesforce that hold half of what is in them."""
        for crm in ("hubspot", "salesforce"):
            home = self.out / f"load-{crm}"
            home.mkdir()
            self.load(Office(crm, home), self.fill_half(crm))

    def fill_half(self, crm: str) -> Callable[[Office], None]:
        """Every other company, person and deal of the files, as the CRM would hold it: some with a rep's own title."""
        t = self.made.tables

        def fill(o: Office) -> None:
            at: dict[str, str] = {}
            for i, name, site, trade, *_ in t["companies.csv"][1::2]:
                at[i] = o.put("accounts", name=name.strip(), site=site, trade=trade)
            for n, r in enumerate(self.contacts[::2]):
                no = ("do_not_contact", "do_not_call") if crm == "hubspot" else ("HasOptedOutOfEmail", "DoNotCall")
                marks = {no[0]: r["Unsubscribed from all email"] == "true", no[1]: r["Do Not Call"] == "Yes"}
                o.put("contacts", at.get(r["Associated Company IDs (Primary)"], ""), first=r["First Name"],
                      last=r["Last Name"], title="Kept by a rep" if n % 5 == 0 else r["Job Title"], phone=r["Phone Number"],
                      email=fake_crm.address(r["Email"]).lower(),
                      **{k: str(v).lower() if crm == "hubspot" else v for k, v in marks.items() if v})  # fmt: skip

        return fill

    def load(self, o: Office, fill: Callable[[Office], None]) -> None:
        crm, plans = o.crm, list[load_run.Plan]()
        fill(o)
        before = {k: {i: dict(v) for i, v in some.items()} for k, some in o.w.recs.items()}
        files = [self.out / "in" / n for n in self.made.tables]

        def plan(_: Say) -> None:
            with o.desk() as d:
                plans.append(load_run.plan(d, files, load_run.Options(currency="USD")))

        def apply(_: Say) -> None:
            done = o.go(plans[0])
            self.need((done.status, done.reason) == ("applied", ""), f"{crm} load: it finishes", done)
            self.need(set(done.adds) == {"checked"}, f"{crm} load: every new record is there and whole", done.adds)

        self.step(f"{crm}: match the files", plan, code=None)
        p = plans[0]
        rows = o.table(p, load_run.ROWS_CSV)
        self.step(f"{crm}: load the files", apply, code=None)
        self.loaded(o, before, rows)
        self.step(f"{crm}: match them again", plan, code=None)
        # One that waited for its company's answer may go in now, when that company is known from the first load.
        waited = {(r["row"], r["record"]) for r in rows if r["answer"] == "check"}
        twice = [r for r in o.table(plans[1], load_run.ROWS_CSV)
                 if r["answer"] == "add" and (r["row"], r["record"]) not in waited]  # fmt: skip
        self.need(not twice, f"{crm} load: nothing is added twice", len(twice), twice[:2])

    def loaded(self, o: Office, before: dict[str, Any], rows: Sequence[dict[str, str]]) -> None:
        crm, field = o.crm, NAMES[o.crm]
        mail = field["email"]
        for kind, some in before.items():
            for i, was in some.items():
                now = o.w.recs[kind].get(i, {})
                self.need(all(now.get(n) == v for n, v in was.items() if str(v) != "False"),
                          f"{crm} load: what the CRM had stays as it was", i, was, now)  # fmt: skip
        new = [v for i, v in o.w.recs["contacts"].items() if i not in before["contacts"]]
        had = {v.get(mail) for v in before["contacts"].values()}
        twice = [a for a, n in Counter(v[mail].lower() for v in new if v.get(mail)).items() if n > 1 or a in had]
        self.need(not twice, f"{crm} load: nobody is added twice", len(twice), twice[:2])
        there = {str(v.get(mail, "")).lower() for v in o.w.recs["contacts"].values()}
        listed = {r["row"] for r in rows if r["record"] == "contact" and r["answer"] in ("check", "skip")}
        flat = self.made.tables["expo-leads.csv"]
        address = {f"contacts-row-{n}": r["Email"].strip().lower() for n, r in enumerate(self.contacts, 2)}
        address |= {f"expo-leads-row-{n}": r[4] for n, r in enumerate(flat[1:], 2)}
        gone = self.made.addresses - there
        lost = [a for row, a in address.items() if a in gone and row not in listed]
        self.need(not lost, f"{crm} load: everyone is in, or on the list with why not", len(lost), lost[:2])
        no = "do_not_contact" if crm == "hubspot" else "HasOptedOutOfEmail"
        heard = {str(v[mail]).lower() for v in o.w.recs["contacts"].values() if v.get(mail) and v.get(no) in (True, "true")}
        ours = {a for row, a in address.items() if row not in listed}
        self.need(self.stopped & ours <= heard, f"{crm} load: everyone who said no is marked", len(self.stopped & ours - heard))
        ask = sum(r["answer"] == "check" for r in rows)
        self.asked[crm] = ask, len(rows)
        firm = {i: v[field["name"]] for i, v in o.w.recs["accounts"].items() if field["name"] in v}
        by_mail = {p.email: p for p in self.made.people if p.email}
        astray = [(v[mail], firm.get(at)) for i, v in o.w.recs["contacts"].items() if i not in before["contacts"]
                  and (at := o.w.at["contacts"][i]) and (who := by_mail.get(str(v.get(mail, "")).lower()))
                  and dedupe.split_name(firm.get(at, ""))[0] != dedupe.split_name(who.company.name)[0]]  # fmt: skip
        sites = {i: dedupe.base_domain(v[field["site"]]) for i, v in o.w.recs["accounts"].items() if v.get(field["site"])}
        astray += [(v[mail], sites[at]) for i, v in o.w.recs["contacts"].items() if i not in before["contacts"]
                   and (at := o.w.at["contacts"][i]) in sites and (who := by_mail.get(str(v.get(mail, "")).lower()))
                   and who.company.site and sites[at] != dedupe.base_domain(who.company.site)]  # fmt: skip
        self.need(not astray, f"{crm} load: everyone is at their own company", len(astray), astray[:2])

    def fields(self) -> None:
        """The messy fields of the same company's HubSpot and Salesforce, put right by one cleanup each."""
        for crm in ("hubspot", "salesforce"):
            t = fields.trial(self.seed, self.leads, crm)
            self.wrong += t.wrong
            for name, seconds in t.times.items():
                self.times.append((f"{crm} fields: {name}", seconds))
                self.need(seconds < SLOW, f"{crm} fields: {name}: takes under {SLOW:.0f} seconds", round(seconds))
            self.fixed[crm] = t.count

    def invoices(self) -> None:
        """Three years of invoices for as many customers as there are leads, and who among them is slipping."""
        end = datetime.now(UTC).date() - timedelta(days=1)
        made = old_invoices.make(self.seed, self.leads, end)
        files = made.write(self.out / "invoices")
        self.step("find the slipping customers", lambda say: slipping.main(
            ["--tenant", "acme", "--out", str(self.out), "--files", *map(str, files)], say=say))  # fmt: skip
        with (self.out / slipping.FOLDER / slipping.LIST).open(encoding="utf-8-sig", newline="") as f:
            wrong, on = old_invoices.check(made, list(csv.DictReader(f)))
        self.need(not wrong, "slipping: every customer is where their invoices put them", len(wrong), wrong[:2])
        steady = sum(n for k, n in on.items() if k.startswith("steady: "))
        self.need(on["steady: ready"] * 100 <= steady, "slipping: fewer than 1 steady customer in 100 is called slipping",
                  on["steady: ready"], steady)  # fmt: skip

    def regular(self) -> None:
        """The check a timer makes, on a whole CRM each time: the first, and the next one a month later."""
        yes_and = {"HUBSPOT_TOKEN": "t", "SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_CLIENT_ID": "c",
                   "SALESFORCE_CLIENT_SECRET": "s", **tm.ENV}  # fmt: skip
        for name, crm in (("hubspot", fake_crm.HubSpot(self.made)), ("salesforce", fake_crm.Salesforce(self.made)), ("csv", None)):
            out = self.out / f"regular-{name}"
            out.mkdir()
            self.mail_on(out)
            wire = ReadOnly(crm)
            base = ["--tenant", "acme", "--crm", name, "--out", str(out), "--db", str(out / "warehouse.db")]

            def go(*do: str, base: Sequence[str] = base, wire: ReadOnly = wire) -> Callable[[Say], object]:
                return lambda say: regular_check.main([*base, *do], env=yes_and, transport=wire, say=say, ask=lambda _: "yes")

            self.step(f"{name}: set up the regular check", go("--every", "month", "--email", "ana@acme.example"))
            drop = out / regular_state.FILES / "acme"
            if crm is None:
                self.made.write(drop)
            self.step(f"{name}: the first regular check", go("--run"))
            made = out / "cleanup" / "acme" / name
            listed = worklist.proposals(made)
            merges = sum(p.kind == "merge" for p in listed)
            first = regular_state.state(regular_state.home(out, "acme", name))["found"]
            self.need(merges > self.leads / 20 and (first["merges"], first["details"]) == (merges, len(listed) - merges),
                      f"{name}: the summary counts what is on the lists", merges, first)  # fmt: skip
            # A month goes by, 50 companies with a website (two with only a name in common may be two companies) are
            # typed in again, and someone said no to a pair.
            worklist.answer(made, {listed[0].id: worklist.Answer("no")})
            for answered in (made / worklist.MERGES, made / worklist.FIXES):
                os.utime(answered, (0, 0))
            for file in (regular_state.SCHEDULE, regular_state.STATE):
                path = regular_state.home(out, "acme", name) / file
                path.write_text(re.sub(r"\d{4}-\d\d-\d\dT[\d:]{8}Z", lambda m: (datetime.fromisoformat(m[0]) - timedelta(
                    days=40)).strftime(regular_check.STAMP), path.read_text(encoding="utf-8")), encoding="utf-8")  # fmt: skip
            header = self.made.tables["companies.csv"][0]
            extra = [dict(zip(header, r, strict=True)) for r in self.made.tables["companies.csv"][1:]
                     if r[0] in {c.id for c in self.made.companies[:50]} and r[2]]  # fmt: skip
            if crm is None:
                rows = [[*r.values()] for r in extra]
                with (drop / "more.csv").open("w", encoding="utf-8", newline="") as f:
                    csv.writer(f).writerows([header, *([str(900_000_000 + n), *r[1:]] for n, r in enumerate(rows))])
            for n, r in enumerate(extra if crm else []):
                assert crm is not None
                crm.put("companies", {**r, header[0]: str(900_000_000 + n)}, datetime.now(UTC))
            self.step(f"{name}: the next month's regular check", go("--run"))
            found = regular_state.state(regular_state.home(out, "acme", name))["found"]
            self.need(not found["look"] and len(extra) <= found["dupes"] <= 2 * len(extra),
                      f"{name}: each new copy of a company is in the summary, and nothing old", len(extra), found)  # fmt: skip
            self.need(any(p.id == listed[0].id and p.decision == "no" for p in worklist.proposals(made)),
                      f"{name}: an answer from last month is kept")  # fmt: skip
            self.need(len(wire.mail) == 2 and all(len(m) < 4000 for m in wire.mail), f"{name}: one short email a check", len(wire.mail))
            self.need(not wire.wrote, f"{name}: nothing in the CRM is changed", wire.wrote[:2])

    def win_back(self) -> None:
        """The CRM's companies buy, and thousands it has never heard of. Whoever slipped comes back with a contact, in
        each CRM that was read, and one day of the emails goes out."""
        by_name: dict[str, set[str]] = defaultdict(set)
        for c in self.made.companies:
            by_name[c.name.casefold()].add(c.id)
        firms = list(dict.fromkeys(c.name for c in self.made.companies))
        gone = {c.name for c in self.made.companies if len(by_name[c.name.casefold()]) > 1}
        end = datetime.now(UTC).date() - timedelta(days=1)
        staff: dict[str, list[old_crm.Person]] = defaultdict(list)
        for p in self.made.people:
            staff[p.company.id].append(p)
        for crm in ("csv", *self.wires):
            # As many customers as leads once; then only those the CRM has, whose people are another CRM's to read.
            made = old_invoices.make(self.seed + 1, self.leads if crm == "csv" else len(firms), end, "flat", firms, gone)
            files = [str(p) for p in made.write(self.out / "their-invoices")]
            out = self.out / f"{crm}-win-back"
            out.mkdir()
            self.mail_on(out)
            box = Mailbox(self.wires.get(crm))
            env = {**ENV, "HUBSPOT_TOKEN": "t", "SALESFORCE_INSTANCE_URL": "https://acme-dev.my.salesforce.com",
                   "SALESFORCE_ACCESS_TOKEN": "t"}  # fmt: skip
            args = ["--tenant", "acme", "--crm", crm, "--out", str(self.out), "--db", str(out / "warehouse.db"), "--name", "Acme Supply",
                    "--files", *files, "--send"]  # fmt: skip
            self.step(f"{crm}: who to win back, and one day of emails", lambda say: win_back.main(
                args, env=env, transport=box, say=say, ask=yes, interactive=lambda: True))  # noqa: B023  # fmt: skip
            with (self.out / win_back.FOLDER / win_back.LIST).open(encoding="utf-8-sig", newline="") as f:
                self.right_people(crm, list(csv.DictReader(f)), made, by_name, staff)
            self.need((self.out / win_back.FOLDER / win_back.PAGE).stat().st_size < CONFIRM, f"{crm}: the win-back page opens")
            to = sent_to(box)
            self.need(0 < len(to) == len(set(to)) and not set(to) & self.stopped, f"{crm}: win-back emails go to people who allow them",
                      len(to))  # fmt: skip

    def right_people(self, crm: str, rows: Sequence[dict[str, str]], made: old_invoices.Made, by_name: dict[str, set[str]],
                     staff: dict[str, list[old_crm.Person]]) -> None:  # fmt: skip
        """Each customer's contact against who really works there, and what each of them said."""
        dealing = {self.made.who[d[7]] for d in self.made.tables["deals.csv"][1:] if d[8] == "false"}
        got = {r["Customer"].casefold().replace(", inc.", "").strip(): r for r in rows}
        missing = [b.name for b in made.buyers if b.kind == "stopped" and len(b.orders) >= 4 and b.name.casefold() not in got]
        self.need(not missing and len(got) == len(rows), f"{crm} win-back: everyone who stopped is there once", len(missing), missing[:2])
        sites = {c.id: c.site for c in self.made.companies}
        phones: dict[str, set[str]] = defaultdict(set)
        for address, number in ((r["Email"], r["Phone Number"]) for r in self.contacts):
            phones[address.strip().lower()] |= {number} - {""}
        for x in self.made.tables["expo-leads.csv"][1:]:
            phones[x[4]] |= {x[5]} - {""}
        off = {n for a in self.stopped for n in phones[a]}
        good = Counter[str]()
        for name, r in got.items():
            who, sure = by_name.get(name, set()), r["Status"] in ("Email ready", "Call them")
            good[r["Status"]] += 1
            at = r["CRM Record"].removeprefix(f"{crm}:").removeprefix("001").lstrip("0")  # a file's row has a made-up id
            self.need(not r["CRM Record"] or (len(who) == 1 and (crm == "csv" or self.made.who.get(at) in who)),
                      f"{crm} win-back: a customer is matched to their own company", name, r["CRM Record"])  # fmt: skip
            self.need(not sure or not who & dealing, f"{crm} win-back: nobody with an open deal is ready", name)
            self.need(sure == (not r["Check First"]), f"{crm} win-back: what isn't ready says why", name, r["Status"])
            self.need((r["Status"] == "Email ready") == bool(r["Email Text"]) and "{" not in r["Email Text"],
                      f"{crm} win-back: only who is ready has an email", name)  # fmt: skip
            if not r["Contact"] and not r["Email"] and not r["Phone"]:
                self.need(not sure, f"{crm} win-back: who is ready has a contact", name)
                continue
            there = [p for c in who for p in staff[c]]
            one = self.by_address.get(r["Email"].strip().lower())
            self.need(not r["Email"] or (one in there if one else r["Email"].strip().lower().split("@")[-1] in {
                sites[c] for c in who}), f"{crm} win-back: the contact works there", name, r["Email"])  # fmt: skip
            self.need(r["Email"].strip().lower() not in self.stopped, f"{crm} win-back: nobody who opted out is given for email", name)
            called = [p for p in there if p == one or (not r["Email"] and " ".join(p.name) == r["Contact"])]
            self.need(not r["Phone"] or (crm != "hubspot" and not (called and all(p.no_calls for p in called))),
                      f"{crm} win-back: nobody who said not to call is given for a call", name)  # fmt: skip
            buys = ("Buyer", "Director, Procurement")
            if one and one.title not in buys and crm == "csv":  # the two others had some titles changed since
                # One who shares a number with somebody who said no is left alone, on purpose.
                buyers = [p for p in there if p.title in buys and not p.no_mail and not phones[p.email] & off]
                self.need(not buyers, f"{crm} win-back: whoever buys there comes first", name, r["Job Title"])
        known = sum(len(by_name.get(name, ())) == 1 for name in got)
        self.need(good["Email ready"] * 3 >= known > 0, f"{crm} win-back: a third of those the CRM knows have an email", good, known)
        self.found[crm] = good

    def people_erased(self) -> None:
        """Backed up, one person erased, and the whole business offboarded."""
        base, one = ["--out", str(self.out)], next(iter(self.by_address))
        self.step("back everything up", lambda say: data_ops.run([*base, "backup"], say=say))
        (kept,) = (self.out / "backups" / "csv").glob("*.db")
        db, before = self.out / "crm" / "csv" / "warehouse.db", len(self.rows(self.out / "crm" / "csv" / "warehouse.db", "contacts"))
        with warehouse.connect(db) as conn:
            conn.execute("DELETE FROM contacts")
        self.step("put a backup back", lambda say: data_ops.run([*base, "restore", str(kept)], say=say, ask=lambda _: "restore"))
        self.need(len(self.rows(db, "contacts")) == before > 0, "a backup brings everyone back")
        self.step("erase one person", lambda say: data_ops.run([*base, "erase", "--tenant", "acme"], say=say, ask=lambda _: one))
        for db in (self.out / "crm").glob("*/warehouse.db"):
            left = {c["email_hash"] for c in self.rows(db, "contacts")}
            self.need(email_hash(one) not in left and len(left) > 1, "the person is gone, and only that person", db.parent.name)
        self.step("offboard the business", lambda say: data_ops.run([*base, "offboard", "--tenant", "acme"], say=say, ask=lambda _: "acme"))
        self.need(not list((self.out / "crm").glob("*")), "nothing of the business is left")


# In order: the later ones use what the earlier ones left.
PARTS: dict[str, Callable[[Trial], None]] = {
    "files": Trial.files, "cleanup": Trial.cleanup, "outreach": Trial.outreach, "hand": Trial.hand, "paid": Trial.paid,
    "changed": Trial.changed, "hubspot": Trial.hubspot, "salesforce": Trial.salesforce, "sign-ups": Trial.sign_ups, "opt-outs": Trial.opt_outs,
    "page": Trial.page, "load": Trial.loads, "fields": Trial.fields, "invoices": Trial.invoices,
    "win-back": Trial.win_back, "regular": Trial.regular,
    "erase": Trial.people_erased}  # fmt: skip


def yes(question: str) -> str:
    """The person types exactly what they were asked to."""
    return question.removeprefix("Type ").split(" to ")[0]


def trial(seed: int, leads: int, only: Sequence[str] = ()) -> Trial:
    with tempfile.TemporaryDirectory(prefix="gtm-scale-") as folder:
        t = Trial(seed, leads, Path(folder))
        for name, part in PARTS.items():
            if not only or name in only:
                try:
                    part(t)
                except Stopped as err:
                    t.wrong.append(str(err))
        return t


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, nargs="+", default=[1])
    ap.add_argument("--leads", type=int, default=LEADS)
    ap.add_argument("--only", nargs="+", choices=PARTS, default=[], help="files comes first: the others need it")
    args = ap.parse_args(argv)
    wrong: list[str] = []
    for seed in args.seeds:
        t = trial(seed, args.leads, args.only)
        p = t.made.planted
        print(f"seed {seed}: {args.leads:,} leads over {p['years']} years: {p['companies']:,} companies with "
              f"{p['company copy']:,} copies, {p['people']:,} people with {p['contact copy']:,} copies")  # fmt: skip
        for name, seconds in t.times:
            print(f"  {seconds:6.1f} s  {name}")
        for crm, (ask, rows) in t.asked.items():
            print(f"  {crm}: {ask:,} of {rows:,} rows of the load wait for a person's answer")
        for crm, n in t.fixed.items():
            print(f"  {crm}: {n['  of them listed with that answer']:,} of {n['messes with one right answer']:,} messy fields "
                  f"listed with the right answer, {n['approved and written']:,} fields written")  # fmt: skip
        for crm, n in t.found.items():
            print(f"  {crm}: to win back: " + ", ".join(f"{k} {v:,}" for k, v in n.most_common()))
        print(f"  {t.later} duplicate(s) wait for the next cleanup")
        wrong += t.wrong
    print(f"{len(args.seeds)} run(s) of {args.leads:,} leads, {len(wrong)} thing(s) wrong; peak memory "
          f"{resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024} MB")  # fmt: skip
    for x in wrong[:40]:
        print(f"  WRONG: {x}")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(main())
