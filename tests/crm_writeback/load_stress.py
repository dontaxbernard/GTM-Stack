"""Stress test for loading a file into the CRM: random small CRMs and messy files, with one kind of trouble in each run.

    python -m tests.crm_writeback.load_stress --runs 40000 --workers 4 [--crm salesforce] [--only lost]

A run is a CRM, a file, a person's random answers, one load with trouble, a check, and loads without trouble until
nothing is left to add. `held` then checks what the CRM really holds against the file and the CRM as it was, with code
that shares nothing with the code under test. A seed gives the same run every time. Simulated: no network."""

from __future__ import annotations

import argparse
import copy
import random
import re
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack.core.client import Response
from gtm_stack.crm_writeback import load_run
from tests.crm_writeback.load_desk import NAMES, Office, csv_text

CRMS = ("hubspot", "salesforce")
ATTACKS = ("calm", "lost", "refused", "busy", "typing", "dies", "locked", "workflow")
NEW = " (new)"  # what the CRM's own workflow puts behind a new title and a new deal's name
FIRMS = (("Birch Labs", "birch.example"), ("Birch Labs", "birch-tx.example"), ("Alder Foods", "alder.example"),
         ("Cedar Co", "cedar.example"), ("Dawn Steel", "dawn.example"))  # fmt: skip
WHO = (("Ana", "Ruiz"), ("Anna", "Ruiz"), ("Bo", "Lee"), ("Cy", "Lee"), ("José", "Pérez"), ("Zoë", ""), ("", "Oak"))
PHONES = ("", "", "415-555-0101", "(415) 555-0102", "+1 415 555 0103", "call me")
TITLES = ("", "CEO", "Owner", "=1+1", "Buyer\nWest")
STAGES = ("Discovery", "Proposal", "Closed Won", "closed lost", "Handshake", "")
AMOUNTS = ("", "1200", "$1,200.00", "€50", "lots", "0")
DAYS = ("2026-03-31", "2026-04-01", "")
YES = ("", "", "", "yes", "TRUE", "x")
LATER = datetime.now(UTC) + timedelta(days=1)  # far enough that a slow run never catches up with it


class Died(BaseException):
    """The program was killed."""


def need(ok: object, promise: str, *seen: object) -> None:
    if not ok:
        raise AssertionError(f"{promise}: {seen!r}"[:700])


def a_file(r: random.Random) -> list[dict[str, str]]:
    rows = []
    for _ in range(r.randint(1, 8)):
        name, site = r.choice(FIRMS)
        first, last = r.choice(WHO)
        mail = r.choice(("", f"{first or last}.{r.choice(('a', 'b'))}@{site}".lower(), "shared@gmail.com", "x@"))
        mail = mail.encode("ascii", "ignore").decode()
        row = {"Company": r.choice((name, name, name.upper(), f"{name} Inc", "")),
               "Website": r.choice((site, f"https://www.{site}/", "")), "Industry": r.choice(("", "Steel", "Foods")),
               "First Name": first, "Last Name": last, "Email": r.choice((mail, mail.upper())),
               "Job Title": r.choice(TITLES), "Phone": r.choice(PHONES), "Email Opt Out": r.choice(YES),
               "Do Not Call": r.choice(YES), "Notes": "x"}  # fmt: skip
        if r.random() < 0.4:
            row |= {"Deal Name": r.choice(("Renewal", "New vans", "")), "Deal Stage": r.choice(STAGES),
                    "Amount": r.choice(AMOUNTS), "Close Date": r.choice(DAYS)}  # fmt: skip
        if r.random() < 0.15:
            row |= {"First Name": "", "Last Name": "", "Email": "", "Phone": "", "Job Title": ""}
        rows.append(row)
        if r.random() < 0.15:
            rows.append(dict(row))
    return rows


def a_crm(r: random.Random, o: Office) -> None:
    taken: set[str] = set()
    firms = [o.put("accounts", name=r.choice((n, f"{n} LLC")), site=r.choice((s, s, "")),
                   trade=r.choice(("", "Steel"))) for n, s in r.sample(FIRMS, r.randint(0, 4))]  # fmt: skip
    no = ("do_not_contact", "do_not_call") if o.crm == "hubspot" else ("HasOptedOutOfEmail", "DoNotCall")
    for _ in range(r.randint(0, 4)):
        first, last = r.choice(WHO)
        mail = f"{first or last}.{r.choice(('a', 'b'))}@{r.choice(FIRMS)[1]}".lower().encode("ascii", "ignore").decode()
        if o.crm == "hubspot" and mail in taken:
            continue
        taken.add(mail)
        kind = "leads" if o.crm == "salesforce" and r.random() < 0.2 else "contacts"
        said = {no[r.randrange(2)]: "true" if o.crm == "hubspot" else True} if r.random() < 0.3 else {}
        if kind == "leads":
            o.w.put("leads", {"Name": f"{first} {last}".strip(), "Email": mail, **said})
        else:
            o.person(first, last, mail, r.choice(("", *firms)), title=r.choice(("", "Boss")),
                     phone=r.choice(("", "415-555-0101")), **said)  # fmt: skip


def answer(r: random.Random, o: Office, new: set[str], same: set[str]) -> None:
    """A person's answers, some right and some careless. `new`: the names called new. `same`: the records picked."""
    folder = o.checks.parent
    for q in load_run.questions(folder):
        said = r.choice(("same", "new", ""))
        pick = r.choice(q.near)[0] if said == "same" and q.near else ""
        load_run.answer(folder, q.id, said, pick)
        same |= {pick} - {""}
        if said == "new" or (pick and len(q.near) > 1):  # the same as one of them says it is none of the others
            new.add(q.name)


def trouble(r: random.Random, o: Office, attack: str, typed: list[tuple[str, str]]) -> None:
    calls, at = [0], r.randint(1, 4)

    def during(what: str, rows: Any) -> Any:
        calls[0] += 1
        if attack == "refused":
            return Response(400, {}, b"{}") if r.random() < 0.5 else None
        if calls[0] != at:
            return None
        if attack == "lost":
            return r.choice(("lost", "landed", "garbled", "cut"))
        if attack == "workflow":
            return "landed"
        if attack == "dies":
            raise Died
        if attack == "busy":
            return Response(429, {}, b"{}")
        return None

    if attack == "workflow":  # it changes each new record the moment it comes in, and one answer is lost
        real, words = o.w.put, NAMES[o.crm]
        title = {"contacts": words["title"], "opportunities": words["deal"]}

        def put(kind: str, values: Any, company: str = "", i: str = "") -> str:
            f, v = title.get(kind, ""), dict(values)
            if v.get(f) and (kind == "contacts" or (v.get("amount", v.get("Amount")) and v.get(words["day"]))):
                v[f] += NEW
            return real(kind, v, company, i)

        o.w.put = put  # type: ignore[method-assign]
    if attack == "locked":
        o.w.locked = {r.choice(("jobtitle", "email", "industry")), r.choice(("Title", "Email", "Industry"))}
    if attack == "typing":  # a rep types someone in while the approver reads
        first, last = r.choice(WHO)
        i = o.person(first or "Al", last or "Fox", f"{first or last}.a@{FIRMS[0][1]}".lower())
        typed.append(("contacts", i))
    o.w.trouble = during


def run(seed: int, attack: str, tmp: Path, crm: str) -> str:
    r = random.Random(f"{seed} {attack} {crm}")
    with tempfile.TemporaryDirectory(dir=tmp) as home:
        o = Office(crm, Path(home))
        a_crm(r, o)
        if r.random() < 0.15:
            o.w.hidden = {r.choice(("do_not_call", "HasOptedOutOfEmail")), "DoNotCall"}
        rows, options = a_file(r), {"details": r.random() < 0.5, "currency": r.choice(("", "EUR")),
                                    "replace": ("accounts.industry",) if r.random() < 0.3 else ()}  # fmt: skip
        was, ticked = copy.deepcopy(o.w.recs), options["replace"] != ()
        text, typed, new, same = csv_text(*rows), list[tuple[str, str]](), set[str](), set[str]()
        p = o.plan(text, **options)
        need(o.w.recs == was and not o.w.creates, "a plan changes nothing")
        if r.random() < 0.7:
            answer(r, o, new, same)
            p = o.plan(text, **options)
        end = "nothing to do"
        for turn in range(6):
            if not (p.changes or any(n for (_, a), n in p.answers.items() if a == "add")):
                break
            planned, made = sum(n for (_, a), n in p.answers.items() if a == "add"), len(o.w.added)
            old = {(x["record_id"], x["field"]) for x in o.table(p, load_run.AFTER_CSV)}
            sent = len(o.w.updated)
            if turn == 0:
                trouble(r, o, attack, typed)
                was |= {k: v | {i: dict(o.w.recs[k][i]) for kind, i in typed if kind == k} for k, v in was.items()}
            try:
                done = o.go(p)
                end = end if turn else done.status
            except Died:
                end = "died"
            o.w.trouble, o.w.locked = lambda what, sent: None, set()
            need(len(o.w.added) - made <= planned, "no more is added than was shown", len(o.w.added) - made, planned)
            need({(i, f) for _, i, f, *_ in o.w.updated[sent:]} <= old, "only fields that were shown are changed")
            with o.desk() as d:
                done = load_run.check(d, p.run_id, now=LATER)
                need(not done.adds.get("sending") and not done.adds.get("added"), "a check settles every record", done)
                told(o, p, load_run.adds_of(d.conn, "acme", p.run_id), made)
                load_run.save_result(d, p.run_id)
            need(len(o.table(p, load_run.RESULT_CSV)) == len(o.table(p, load_run.ROWS_CSV)), "every row is told of")
            p = o.plan(text, **options)
        else:
            need(False, "loading the same file again comes to an end", p.answers, p.changes)
        held(o, rows, was, new, same, o.table(p, load_run.ROWS_CSV), ticked)
    return end


def told(o: Office, p: load_run.Plan, journal: Sequence[dict[str, Any]], made: int) -> None:
    """The journal says what really happened."""
    ours = {(k, i) for k, i in o.w.added[made:]}
    for a in journal:
        if a["status"] in ("checked", "added_check"):
            need((a["object"], a["record_id"]) in ours, "a record is only called added when it was", a)
            ours.discard((a["object"], a["record_id"]))
    need(not ours, "a record that was added is never called refused", ours, journal)


def at_home(r: dict[str, str], site: str, name: str, rows: Sequence[dict[str, str]]) -> bool:
    """Whether a row puts its person at this company: by website, else by work address, else by name."""
    mail = r["Email"].partition("@")[2].lower()
    said = re.sub(r"https://www\.|/", "", r["Website"]) or ("" if mail == "gmail.com" else mail)
    if said and site:
        return said == site
    if not r["Company"]:  # the company others with the same work address name
        r = next((o for o in rows if o["Company"] and o["Email"].lower().endswith("@" + mail)), r)
    return re.sub(r" (inc|llc)$", "", r["Company"].lower()) == re.sub(r" (inc|llc)$", "", name.lower())


def held(o: Office, rows: Sequence[dict[str, str]], was: dict[str, Any], new: set[str], same: set[str],
         last: Sequence[dict[str, str]], ticked: bool) -> None:  # fmt: skip
    """What the CRM must hold at the end."""
    words = NAMES[o.crm]
    now = {k: {i: {f: v.removesuffix(NEW) if isinstance(v, str) else v for f, v in x.items()} for i, x in some.items()}
           for k, some in o.w.recs.items()}  # fmt: skip
    trade, mail, site = words["trade"], words["email"], words["site"]
    no = ("do_not_contact", "do_not_call") if o.crm == "hubspot" else ("HasOptedOutOfEmail", "DoNotCall")
    for kind, some in was.items():
        for i, old in some.items():
            need(i in now[kind], "nothing is deleted", kind, i)
            for f, v in old.items():
                if v in (False, "") or (f == trade and ticked):
                    continue
                need(now[kind][i].get(f) == v, "what the CRM had stays as it was", kind, i, f, v, now[kind][i].get(f))
    added = {k: {i: v for i, v in some.items() if i not in was[k]} for k, some in now.items()}
    cells = {re.sub(r"\s+", " ", c).strip().lower() for r in rows for c in r.values()}
    for i, v in added["contacts"].items():
        if v.get(mail):
            twins = [j for j, w in now["contacts"].items() if j != i and str(w.get(mail, "")).lower() == v[mail].lower()]
            who = {f"{w.get(words['first'], '')} {w.get(words['last'], '')}".strip()
                   for w in (v, *(now["contacts"][j] for j in twins))}  # fmt: skip
            # one address the file gives to people of different names, once a person said which record each row is
            shared = any(k.startswith("+") for k in same) and len(who) == len(twins) + 1 and not {*twins} & {
                *was["contacts"]} and who <= {f"{r['First Name']} {r['Last Name']}".strip() for r in rows
                                              if r["Email"].lower() == v[mail].lower()}  # fmt: skip
            need(not twins or who & new or shared, "nobody is added twice", v, twins)
            need(any(v[mail].lower() == r["Email"].lower() for r in rows if o.crm == "salesforce" or same or
                     (v.get(words["last"]) or "") == r["Last Name"]), "a person's address is their own", v)  # fmt: skip
            at = o.w.at["contacts"][i]
            if at and at not in same and not any(k.startswith("+") for k in same):
                need(any(at_home(r, now["accounts"][at].get(site) or "", now["accounts"][at][words["name"]], rows)
                         for r in rows if r["Email"].lower() == v[mail].lower()),
                     "a person is at their own company", v, now["accounts"][at])  # fmt: skip
        for f in (words["title"], words["phone"]):
            need(not v.get(f) or v[f].lower() in cells, "every value comes from the file", f, v)
    for r in rows:  # a no in the file is on every record with that address that this load made
        for col, mark in zip(("Email Opt Out", "Do Not Call"), no, strict=True):
            if r[col] and "." in r["Email"]:
                for v in added["contacts"].values():
                    if str(v.get(mail, "")).lower() == r["Email"].lower():
                        need(str(v.get(mark)).lower() == "true" or
                             (mark in o.w.hidden and str(v.get(no[0])).lower() == "true"),
                             "everyone who said no is marked", r, v)  # fmt: skip
    for v in added["accounts"].values():
        copies = [w for w in now["accounts"].values() if w is not v and w.get(site) and w.get(site) == v.get(site)
                and w[words["name"]].lower() == v[words["name"]].lower()]  # fmt: skip
        need(not copies or v[words["name"]] in new, "no company is added twice", v, copies)
    deal = "dealname" if o.crm == "hubspot" else "Name"
    said = Counter(k for r in rows for k in (("accounts", r["Company"].lower()), ("opportunities", r.get("Deal Name")),
                                             ("contacts", f"{r['First Name']} {r['Last Name']}".strip())))  # fmt: skip
    if any(k.startswith("+") for k in same):  # half a name and the other half, said to be one person
        said += Counter({("contacts", f"{a['First Name']} {b['Last Name']}"): 1 for a in rows for b in rows
                         if not a["Last Name"] and not b["First Name"]})  # fmt: skip
    made = Counter([*(("accounts", v[words["name"]].lower()) for v in added["accounts"].values()),
                    *(("opportunities", v[deal]) for v in added["opportunities"].values()),
                    *(("contacts", f"{v.get(words['first'], '')} {v.get(words['last'], '')}".strip())
                      for v in added["contacts"].values())])  # fmt: skip
    need(made <= said, "every new record has a row of its own", made - said)
    need(not [x for x in last if x["answer"] == "add"], "nothing is left to add")
    need(not [x for x in last if x["answer"] in ("check", "skip") and not x["why"]], "a row left out says why")
    need({x["row"] for x in last} >= {f"leads-row-{n}" for n, r in enumerate(rows, 2)
                                      if any((r["Company"], r["Website"], r["First Name"], r["Last Name"], r["Email"]))},
         "every row is answered")  # fmt: skip


def batch(job: tuple[int, int, str | None, str]) -> tuple[Counter[str], list[str]]:
    start, count, only, crm = job
    ends: Counter[str] = Counter()
    broken: list[str] = []
    with tempfile.TemporaryDirectory(dir="/dev/shm" if Path("/dev/shm").is_dir() else None) as tmp:
        for seed in range(start, start + count):
            attack = only or ATTACKS[seed % len(ATTACKS)]
            try:
                ends[f"{attack}: {run(seed, attack, Path(tmp), crm)}"] += 1
            except Exception as err:
                ends[f"{attack}: BROKEN"] += 1
                broken.append(f"seed {seed} {attack} {crm}: {type(err).__name__}: {err}")
    return ends, broken[:50]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=2000, help="for each CRM")
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--only", choices=ATTACKS)
    ap.add_argument("--crm", choices=CRMS)
    ap.add_argument("--show", type=int, default=20)
    args = ap.parse_args(argv)
    size, began = 100, time.monotonic()
    jobs = [(s, min(size, args.start + args.runs - s), args.only, crm) for crm in ([args.crm] if args.crm else CRMS)
            for s in range(args.start, args.start + args.runs, size)]  # fmt: skip
    ends: Counter[str] = Counter()
    broken: list[str] = []
    with ProcessPoolExecutor(args.workers) as pool:
        # One worker runs here: on a Mac, and from Python 3.14, a new process does not see what a test has planted.
        for got, bad in (map if args.workers == 1 else pool.map)(batch, jobs):
            ends += got
            broken += bad
    for k, n in sorted(ends.items()):
        print(f"{n:>9}  {k}")
    print(f"{sum(ends.values())} runs in {time.monotonic() - began:.0f}s; {len(broken)} broken promise(s) listed")
    print("\n".join(broken[: args.show]))
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())
