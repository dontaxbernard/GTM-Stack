"""The messy fields of a 40,000-lead CRM put right by the real monthly cleanup, and every field checked afterwards.

    python -m tests.scale.fields [--seeds 1 2 3] [--leads 40000] [--crm hubspot]

The CRM is one of `old_crm`'s companies. In its titles, phone numbers, company names, cities and websites this plants
messes with one right answer, messes nobody can be sure about, and traps that must be left alone. The code under test
lists what it would write; a person says yes; a manager skips some; staff edit records meanwhile; one cleanup writes the
rest. Then every field there is is looked up again and held against what was planted, by code that shares nothing with
the cleanup. Nothing leaves this computer: both CRMs are fakes.
"""

from __future__ import annotations

import argparse
import csv
import random
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import Client, Monitor
from gtm_stack.crm_writeback import cleanup, desk, worklist
from gtm_stack.crm_writeback.pace import Meter, Pace
from gtm_stack.data import warehouse
from tests.crm_writeback import manager
from tests.crm_writeback import people_stress as ps
from tests.crm_writeback.people_world import TEXT, Force, Hub, _f, sf
from tests.crm_writeback.stress import ENV
from tests.scale import old_crm
from tests.scale.merges import BigForce, BigHub

LEADS = 40_000
Cell = tuple[str, str, str]  # (kind of record, id, what the field holds)

# Each title as most people here write it, then the messy ways that mean the same.
TITLES = {
    "Account Executive": ("ACCOUNT EXECUTIVE", "account executive", " Account  Executive"),
    "Sales Manager": ("Sales Mgr", "SALES MANAGER", "sales mgr."),
    "VP of Sales": ("VP Sales", "Vice President of Sales", "vp, sales", "V.P. of Sales"),
    "Senior Buyer": ("Sr. Buyer", "SR BUYER", "Snr Buyer"),
    "Director of Operations": ("Dir. of Operations", "DIRECTOR OF OPERATIONS", "director, operations"),
    "CEO": ("ceo", "C.E.O.", "Chief Executive Officer"),
    "HR Manager": ("hr manager", "H.R. Manager", "HR Mgr"),
    "IT Director": ("IT DIRECTOR", "it director"),
    "Estimator": ("ESTIMATOR", "Estimator "),
}  # fmt: skip
# Fine as they are, or not ours to touch: short forms that stand for two things, a name people chose, and a "no".
LEAVE = ("CMO", "Chief Medical Officer", "AVP Lending", "Head of Happiness", "DO NOT CONTACT - LEFT", "do not call", "")
GUESS = {"WIDGET WRANGLER": "Widget Wrangler", "zamboni driver": "Zamboni Driver"}  # not all of it is a word we know
CITIES = ("Reno", "Mesa", "Austin", "Fresno")


class Hub2(BigHub):
    known: ClassVar[dict[str, Any]] = {**Hub.known, "accounts": {**Hub.known["accounts"], "country": TEXT},
                                       "contacts": {**Hub.known["contacts"], "city": TEXT}}  # fmt: skip
    names: ClassVar[dict[str, dict[str, str]]] = {
        "accounts": {"name": "name", "site": "domain", "city": "city", "country": "country"},
        "contacts": {"title": "jobtitle", "phone": "phone", "name": "company", "city": "city", "email": "email",
                     "at": "associatedcompanyid"}}  # fmt: skip
    settings: ClassVar[dict[str, str]] = {"fields": "accounts:name,domain,city;contacts:jobtitle,company",
                                          "phones": "contacts:phone"}  # fmt: skip


class Force2(BigForce):
    known: ClassVar[dict[str, Any]] = {
        **Force.known, "accounts": {**Force.known["accounts"], "BillingCountry": _f()},
        "contacts": {**Force.known["contacts"], "MailingCity": _f()}}  # fmt: skip
    names: ClassVar[dict[str, dict[str, str]]] = {
        "accounts": {"name": "Name", "site": "Website", "city": "BillingCity", "country": "BillingCountry"},
        "contacts": {"title": "Title", "phone": "Phone", "city": "MailingCity", "email": "Email", "at": "AccountId"}}
    settings: ClassVar[dict[str, str]] = {"fields": "accounts:Name,Website,BillingCity;contacts:Title",
                                          "phones": "contacts:Phone"}  # fmt: skip


class Messy:
    """The CRM, and what each of its messy fields should say."""

    def __init__(self, seed: int, leads: int, crm: str) -> None:
        self.r, self.crm = random.Random(f"fields:{seed}"), crm
        self.made = old_crm.make(seed, leads)
        self.w: Any = Hub2() if crm == "hubspot" else Force2()
        self.right: dict[Cell, str] = {}  # a mess the CRM's own records settle -> the answer
        self.maybe: dict[Cell, str] = {}  # one they only hint at -> what the hint is
        self.wrong_number: set[Cell] = set()  # one that can only be pointed out
        self.planted: Counter[str] = Counter()
        self.people: dict[str, list[dict[str, str]]] = defaultdict(list)
        self.firms = {c.id: c for c in self.made.companies}
        self.countries: dict[str, str] = {}
        for row in self.made.tables["companies.csv"][1:]:
            c = dict(zip(old_crm.COMPANY, row, strict=True))
            self.countries[row[0]] = c["Country/Region"]
        for row in self.made.tables["contacts.csv"][1:]:
            self.person(dict(zip(old_crm.CONTACT, row, strict=True)))
        for row in self.made.tables["companies.csv"][1:]:
            self.firm(dict(zip(old_crm.COMPANY, row, strict=True)))

    def id(self, obj: str, i: str) -> str:
        return i if self.crm == "hubspot" else sf(obj, i)

    def put(self, obj: str, i: str, values: dict[str, str]) -> None:
        names = self.w.names[obj]
        self.w.recs[obj][self.id(obj, i)] = {names[k]: v for k, v in values.items() if k in names}

    def plant(self, kind: str, into: dict[Cell, str], cell: Cell, answer: str) -> None:
        if cell[2] in self.w.names[cell[0]]:
            into[cell] = answer
            self.planted[kind] += 1

    def person(self, c: dict[str, str]) -> None:
        r, i, at = self.r, self.id("contacts", c["Record ID"]), c["Associated Company IDs (Primary)"]
        title = r.choice(tuple(TITLES))
        if (x := r.random()) < 0.2:
            self.plant("title with one right answer", self.right, ("contacts", i, "title"), title)
            title = r.choice(TITLES[title])
        elif x < 0.25:
            title = r.choice(LEAVE)
        elif x < 0.27:
            title, better = r.choice(tuple(GUESS.items()))
            self.plant("title to ask about", self.maybe, ("contacts", i, "title"), better)
        phone = c["Phone Number"]
        if phone and (x := r.random()) < 0.35:
            phone = self.phone(("contacts", i, "phone"), phone, x, abroad=self.countries[at] == "Mexico")
        firm = self.made.who[at]
        name = c["Primary Associated Company"]
        if (x := r.random()) < 0.1:
            name = ""  # which company it is, the record it is linked to says
        elif x < 0.13:
            name = name.upper()
        mail = c["Email"].strip().lower() if re.fullmatch(r"\S+@\S+\.\S+", c["Email"].strip()) else ""
        said = {"title": title, "phone": phone, "name": name, "email": mail, "at": self.id("accounts", at),
                "city": CITIES[int(firm) % 4] if r.random() < 0.3 else ""}  # fmt: skip
        self.people[at].append({**said, "id": i})
        self.put("contacts", c["Record ID"], said)

    def phone(self, cell: Cell, usual: str, x: float, *, abroad: bool) -> str:
        """The same number written another way, or one that must stay as it is."""
        digits = re.sub(r"\D", "", usual)
        a, b, c = digits[:3], digits[3:6], digits[6:]
        if x < 0.2:
            if not abroad:  # ten digits are a whole number in Mexico as well
                self.plant("phone with one right answer", self.right, cell, usual)
            else:
                self.planted["phone abroad, to leave alone"] += 1
            return self.r.choice((f"{a}-{b}-{c}", f"{a}.{b}.{c}", digits, f"{a} {b} {c}", f"({a}){b}-{c}", f" {usual} "))
        if x < 0.24:
            if not abroad:
                self.plant("phone with one right answer", self.right, cell, f"{usual} x{c[2:]}")
            return f"{a}-{b}-{c} ext. {c[2:]}"
        if x < 0.27:
            if not abroad:
                self.wrong_number.add(cell)
                self.planted["phone with digits missing"] += 1
            return f"{b}-{c}"
        self.planted["phone to leave alone"] += 1
        return self.r.choice((f"+1 {a}-{b}-{c}", f"+52 55 {b} {c}", f"{a}-{b}-{c} or {a}-{b}-0199", "ask at front desk", "do not call"))

    def called(self, i: str, name: str) -> str:
        """A company's own name, or for a junk record what it says."""
        real = self.firms.get(self.made.who[i])
        return real.name if real else name

    def firm(self, c: dict[str, str]) -> None:
        r, i, me = self.r, self.id("accounts", c["Record ID"]), c["Record ID"]
        real, staff = self.firms.get(me), self.people[me]
        name, site = " ".join(c["Company name"].split()), c["Company Domain Name"]
        if self.crm != "hubspot":
            name = name or "[not provided]"
        if real and r.random() < 0.05:
            name = real.name.upper()
            ways = [p["name"] for p in staff if self.crm == "hubspot"]
            sure = real.name in ways
            self.plant("company name with one right answer" if sure else "company name to ask about",
                       self.right if sure else self.maybe, ("accounts", i, "name"), real.name)  # fmt: skip
        if real and not site:
            mails = {p["email"] for p in staff if p["email"]}
            if mails:
                self.plant("website two people's addresses give" if len(mails) > 1 else "website to ask about",
                           self.right if len(mails) > 1 else self.maybe, ("accounts", i, "site"), real.site)  # fmt: skip
        city = r.choice(("", CITIES[int(self.made.who[me]) % 4])) if real else "Reno"
        if real and not city and any(p["city"] for p in staff):
            self.plant("city to ask about", self.maybe, ("accounts", i, "city"), CITIES[int(me) % 4])
        self.put("accounts", me, {"name": name, "site": site, "city": city, "country": c["Country/Region"]})
        for p in staff:
            cell = "contacts", p["id"], "name"
            if self.crm != "hubspot" or p["name"] not in ("", p["name"].upper()) or not name:
                continue
            plain = name not in (name.upper(), name.lower())
            if not p["name"] or (plain and name.upper() == p["name"]):
                self.plant("person's company with one right answer" if plain else "person's company to ask about",
                           self.right if plain else self.maybe, cell, name if plain else self.called(me, name))  # fmt: skip


class Fields:
    """One cleanup of those fields, from the list to the last look."""

    def __init__(self, seed: int, leads: int, crm: str, folder: Path) -> None:
        self.old, self.folder, self.seed = Messy(seed, leads, crm), folder, seed
        self.w, self.r = self.old.w, random.Random(f"approver:{seed}")
        self.wrong: list[str] = []
        self.count: Counter[str] = Counter()
        self.times: dict[str, float] = {}
        self.want = {(o, i): dict(v) for o, some in self.w.recs.items() for i, v in some.items()}
        self.holds = {(o, n): what for o, some in self.w.names.items() for what, n in some.items()}

    def need(self, ok: object, promise: str, *seen: object) -> None:
        if not ok:
            self.wrong.append(f"seed {self.seed} {self.old.crm}: {promise}" + (f": {seen!r}"[:900] if seen else ""))

    def timed(self, name: str, work: Callable[..., Any], /, *a: Any, **k: Any) -> Any:
        start = time.monotonic()
        try:
            return work(*a, **k)
        finally:
            self.times[name] = time.monotonic() - start

    def run(self) -> None:
        name = f"{self.old.crm}-write"
        conn = warehouse.connect(self.folder / "warehouse.db")
        warehouse.migrate(conn)
        more = {k: v for k, v in ps.SETTINGS[self.old.crm].items() if k in ("approver", "instance_url")}
        ig.connect(conn, "acme", name, {"token": "env:GTM_ACME_HS"}, settings={**more, **self.w.settings, "max_fixes": "all"})
        audit = guard.ListAudit()
        ok, why = ig.test(conn, "acme", name, transport=self.w, audit=audit, monitor=Monitor(), env=ENV)
        assert ok, why
        ig.enable(conn, "acme", name)
        c, meter = ig.get(conn, "acme", name), Meter(self.w)

        def client(ops: set[str], calls: int, **kw: Any) -> Client:
            return ig.client(c, transport=meter, audit=audit, monitor=Monitor(), env=ENV, sleep=lambda s: None,
                             approve=guard.approver(ops, calls), **kw)  # fmt: skip

        d = ps.Quick("acme", self.old.crm, self.folder, self.folder / "work", conn, c, client(set(), 0), client,
                     Pace(meter, sleep=self.w.wait), audit)  # fmt: skip
        d.synced = self.synced()
        self.timed("make the list", d.make_lists)
        self.listed(d)
        self.clean(d)
        d.synced = self.synced()
        self.timed("make the next list", d.make_lists)
        again = [p for p in d.proposals() if p.kind == "correct" and (cell := self.cell(p)) in self.done
                 and p.change_to not in ("", self.done[cell])]  # fmt: skip
        self.need(not again, "what was put right is not asked about again", len(again), again[:2])
        self.undo(d, c.provider.writes)
        conn.close()

    def undo(self, d: desk.Desk, writes: Any) -> None:
        """Take the whole cleanup back: every field says again what it said, what staff typed meanwhile included."""
        back = self.timed("plan the undo", wb.undo, d.conn, "acme", d.adapter, self.run_id, client=d.client)
        self.need(len(back.rows) == len(self.done), "the undo has every field that was written", len(back.rows), len(self.done))
        yes = d.approved(set(writes), len(back.rows))
        done = self.timed("undo it", wb.apply, d.conn, "acme", d.adapter, back.run_id, client=yes, who="stress")
        self.need(done.status == "applied", "the undo finishes", done.status, done.reason)
        off = [(k, v) for k, v in self.want.items() if {n: x or "" for n, x in self.w.recs[k[0]][k[1]].items()} != v]
        self.need(not off, "an undo leaves every field as it was", len(off), off[:2])

    def synced(self) -> dict[str, list[dict[str, Any]]]:
        out = ps.sync(self.w)
        for a in out["accounts"]:
            a["region"] = self.w.recs["accounts"][a["account_id"].split(":", 1)[1]][self.w.names["accounts"]["country"]]
        return out

    def true_name(self, cell: Cell, name: str) -> bool:
        """Whether that is what the company, or the one this person is at, is called."""
        obj, i, what = cell
        at = i if obj == "accounts" else self.w.recs[obj][i][self.w.names[obj]["at"]]
        firm = self.old.firms.get(self.old.made.who[at if self.old.crm == "hubspot" else at[3:].lstrip("0")])
        return what == "name" and firm is not None and re.sub(r",? (Inc\.|LLC)\Z", "", name) == firm.name

    def cell(self, p: worklist.Proposal) -> Cell:
        obj = worklist.OBJECT[p.record]
        return obj, p.record_id.split(":", 1)[1], self.holds[obj, p.field]

    def leaves(self, cell: Cell, going: set[tuple[str, str]]) -> bool:
        """Whether the record, or the company it is at, may be merged first: that can rename it, or move it abroad."""
        at = self.w.names["contacts"]["at"]
        return cell[:2] in going or (
            cell[0] == "contacts" and cell[2] in ("name", "phone") and ("accounts", self.w.recs["contacts"][cell[1]][at]) in going)

    def listed(self, d: desk.Desk) -> None:
        """What is proposed against what was planted, then a person's answers."""
        old, asked = self.old, {self.cell(p): p for p in d.proposals() if p.kind == "correct"}
        going = {(worklist.OBJECT[p.record], i.split(":", 1)[1]) for p in d.proposals() if p.kind == "merge"
                 for i in (p.record_id, p.merge_record_id)}  # fmt: skip
        self.count["fields on the list"] = len(asked)
        for cell, right in old.right.items():
            if self.leaves(cell, going):
                continue
            self.count["messes with one right answer"] += 1
            p = asked.get(cell)
            if p is None or p.change_to != right:
                self.need(False, "a mess with one right answer is on the list with it", cell, right, p)
            else:
                self.count["  of them listed with that answer"] += 1
        for cell, hint in old.maybe.items():
            if not self.leaves(cell, going):
                self.count["messes to ask about"] += 1
                p = asked.get(cell)
                self.count["  of them asked, with the likely answer"] += p is not None and p.guess == hint
                self.need(p and p.guess == hint, "a mess nobody can be sure about is asked about", cell, hint, p)
        for cell in old.wrong_number:
            if self.leaves(cell, going):
                continue
            p = asked.get(cell)
            self.count["wrong numbers"] += 1
            self.count["  of them pointed out"] += p is not None
            self.need(p and "digits" in p.why and not p.change_to and not p.guess, "a wrong number is pointed out", cell, p)
        said = {}
        for cell, p in asked.items():
            known = old.right.get(cell)
            self.need(p.change_to in ("", known) or self.true_name(cell, p.change_to), "only a sure answer is ready to approve", cell, p, known)
            self.need(not (p.change_to and p.guess), "a guess is never the value to write", p)
            if cell[2] == "phone":
                self.need(_digits(p.change_to or p.value_now) == _digits(p.value_now), "no digit changes", p)
            if p.change_to:
                said[p.id] = worklist.Answer(self.r.choice(("yes",) * 9 + ("no",)))
            elif p.guess and p.guess == old.maybe.get(cell) and self.r.random() < 0.5:
                said[p.id] = worklist.Answer("yes", p.guess)
        self.timed("answer it", d.answer, said)
        self.yes = {self.cell(p): said[p.id].change_to or p.change_to for p in asked.values()
                    if p.id in said and said[p.id].decision == "yes"}  # fmt: skip

    def clean(self, d: desk.Desk) -> None:
        run = self.run_id = self.timed("plan it", d.plan).run_id
        self.need(not self.w.written, "nothing is written before the manager's yes")
        with manager.quick():
            _, page = self.timed("write the manager's page", d.ask, run, "Ray Pike")
        text = page.read_text(encoding="ascii")
        items = manager.shown(text)["items"]
        self.need(len(items) == len(self.yes), "the manager sees every correction with a yes", len(items), len(self.yes))
        self.count["bytes of the manager's page"] = len(text)
        rows = d.conn.execute("SELECT object, record_id, field FROM crm_writes WHERE run_id = ?", (run,)).fetchall()
        no = {n for n in range(len(items)) if self.r.random() < 0.02}
        self.timed("read their answer", d.hear, run, manager.answer(text, skip=no))
        left = {(o, i, self.holds[o, f]) for o, i, f in rows} - {
            (o, i, self.holds[o, f]) for o, i, f in d.conn.execute(
                "SELECT object, record_id, field FROM crm_writes WHERE run_id = ? AND status = 'planned'", (run,))}  # fmt: skip
        self.need(len(left) == len(no), "each skipped correction leaves the plan", len(left), len(no))
        c = self.timed("show the last question", d.confirmation, run)
        self.need(len(c.corrections) == len(self.yes) - len(no), "the last question has every correction that is left")
        edited = set()
        for obj, i, what in self.r.sample(sorted(set(self.yes) - left), min(40, len(self.yes) // 20)):
            f = self.w.names[obj][what]
            self.w.recs[obj][i][f] = self.want[obj, i][f] = "typed by staff"
            edited.add((obj, i, what))
        done = self.timed("write them", d.apply, run, name=c.approver, phrase=c.phrase, digest=c.digest, user="stress")
        self.need(done.status == "applied", "it finishes", done.status, done.reason)
        self.timed("save the result", d.save_result, run)
        self.done = {k: v for k, v in self.yes.items() if k not in left | edited}
        self.count |= {"approved and written": len(self.done), "skipped by the manager": len(no),
                       "edited by staff meanwhile": len(edited)}  # fmt: skip
        folder = d.run_folder(run)
        self.check(folder / cleanup.BEFORE_CSV, folder / cleanup.AFTER_CSV)

    def check(self, before: Path, after: Path) -> None:
        for (obj, i, what), v in self.done.items():
            f = self.w.names[obj][what]
            self.need(self.want[obj, i][f] != v, "every write changes something", obj, i, f, v)
        want = {k: dict(v) for k, v in self.want.items()}
        for (obj, i, what), v in self.done.items():
            want[obj, i][self.w.names[obj][what]] = v
        bad = [(k, v, now) for k, v in want.items() if (now := self.w.recs[k[0]].get(k[1])) != v]
        self.need(not bad, "each approved field says what was approved, and all else is as it was", len(bad), bad[:2])
        self.need(len(self.w.written) == len(self.done), "nothing else is written", len(self.w.written), len(self.done))
        for path, of in ((before, self.want), (after, want)):
            with path.open(encoding="utf-8-sig", newline="") as f:
                saved = {tuple(map(str, r.values())) for r in csv.DictReader(f)}
            text = {x for row in saved for x in row}
            lost = [k for k in self.done if (v := of[k[:2]][self.w.names[k[0]][k[2]]]) and v not in text and f"'{v}" not in text]
            self.need(not lost, f"{path.name} holds each value", len(lost), lost[:2])


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def trial(seed: int, leads: int, crm: str) -> Fields:
    with tempfile.TemporaryDirectory(prefix="gtm-fields-") as folder:
        t = Fields(seed, leads, crm, Path(folder))
        t.run()
        return t


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, nargs="+", default=[1])
    ap.add_argument("--leads", type=int, default=LEADS)
    ap.add_argument("--crm", choices=("hubspot", "salesforce"))
    args = ap.parse_args(argv)
    wrong: list[str] = []
    for seed in args.seeds:
        for crm in [args.crm] if args.crm else ["hubspot", "salesforce"]:
            t = trial(seed, args.leads, crm)
            print(f"seed {seed}, {crm}: {args.leads:,} leads")
            for name, n in [*sorted(t.old.planted.items()), *t.count.items()]:
                print(f"  {n:9,}  {name}")
            for name, seconds in t.times.items():
                print(f"  {seconds:7.1f} s  {name}")
            wrong += t.wrong
    print(f"{len(wrong)} thing(s) wrong")
    for x in wrong[:40]:
        print(f"  WRONG: {x}")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(main())
