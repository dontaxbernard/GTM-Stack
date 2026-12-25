"""Stress merging people, leads and deals with seeded random CRMs that fight back (`people_world`).

    PYTHONPATH=src python -m tests.crm_writeback.people_stress --runs 1000000 --workers 4 [--start 0] [--crm salesforce]

One run is one made-up CRM of companies, contacts, leads and deals taken through one whole cleanup by the real code:
the list made from its last sync, random answers, the plan, the typed yes, the merges, and a check. While it goes, the
CRM fails, dies half way or loses something in a merge, and people edit the same records. Then the promises below are
held against the CRM's own history. Every run comes from its seed, so a failure is repeated with `--start SEED --runs 1`.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import shutil
import sqlite3
import tempfile
import time
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Client, Monitor
from gtm_stack.crm_writeback import cleanup, desk, twins, worklist
from gtm_stack.crm_writeback.pace import Meter, Pace
from gtm_stack.data import warehouse
from tests.crm_writeback import manager
from tests.crm_writeback.people_world import WORLDS, Force, Hub, World, closed, named, sf
from tests.crm_writeback.stress import ENV, LATER, Died, need

ATTACKS = ("calm", "faults", "crash", "edits", "loses", "slow", "tamper", "answers", "everything", "hides")
SETTINGS = {
    "hubspot": {"fields": "accounts:city;contacts:jobtitle", "max_merges": "100", "approver": "Ana Ruiz"},
    "salesforce": {"fields": "accounts:BillingCity;contacts:Title", "max_merges": "100", "approver": "Ana Ruiz",
                   "instance_url": "https://acme.my.salesforce.com"}}  # fmt: skip
FIRST, LAST = ("Ana", "ANA", "Zoë", "Zoe", "Bo", ""), ("Ruiz", "ruiz", "Ruiz-Diaz", "Oh", "O'Hara", "")
MAILS = ("ana@a.example", "ANA@a.example", "zoe@a.example", "bo@b.example", "info@b.example", "")
PHONES = ("212-555-0101", "+1 (212) 555-0101", "212-555-0102", "")
FREE = ("", "", "COO", "=1+1", "a,b", "two\nlines", "東京", "do not call", "Never contact her", "x" * 200)
DEALS = ("Renewal", "renewal", "Pilot", "=New", "")
NOES = ("hs_email_optout", "HasOptedOutOfEmail", "DoNotCall")
CONSENT = ("", "", "", "Yes", "No", "Asked us to stop")
DAYS = ("", "2024-05-06T00:00:00Z", "2025-01-02T00:00:00Z")
SAID = ("yes", "yes", "yes", "no", "", "not sure")


def hub(r: random.Random, w: Hub) -> None:
    w.new_ids, w.keeps_label, w.page = r.random() < 0.6, r.random() < 0.6, r.choice((1, 2, 100))
    n = iter(r.sample(range(1, 90), 60))  # one number can be a company, a contact and a deal at once
    ids = {k: [str(next(n) if r.random() < 0.7 else r.randint(1, 9)) for _ in range(r.randint(lo, hi))]
           for k, lo, hi in (("accounts", 1, 4), ("contacts", 0, 6), ("opportunities", 0, 5))}  # fmt: skip
    for i in ids["accounts"]:
        w.recs["accounts"][i] = {"name": r.choice(("Alder Labs", "ALDER  LABS", "Birch")), "phone": r.choice(PHONES),
                                 "domain": r.choice(("a.example", "b.example", "")), "city": r.choice(("", "Reno")),
                                 "createdate": r.choice(DAYS), "lifecyclestage": r.choice(("", "lead", "customer"))}  # fmt: skip
    firms = sorted(w.recs["accounts"])
    for i in ids["contacts"]:
        at = r.choice(("", *firms))
        w.recs["contacts"][i] = {
            "firstname": r.choice(FIRST), "lastname": r.choice(LAST), "email": r.choice(MAILS),
            "phone": r.choice(PHONES), "jobtitle": r.choice(FREE), "company": "", "associatedcompanyid": at,
            "how_to_reach": r.choice(FREE), "lifecyclestage": r.choice(("", "lead", "customer")),
            "hs_email_optout": r.choice(("", "", "false", "true")), "num_associated_deals": r.choice(("", "2")),
            "salesforcecontactid": "003X" if r.random() < 0.06 else "", "createdate": r.choice(DAYS),
            "do_not_contact": r.choice(("", "", "", "", "No", "Yes", "2026-05-01")),
            "marketing_consent": r.choice(CONSENT), "hs_lead_status": r.choice(("", "", "", "NEW", "OPEN"))}  # fmt: skip
        if at:
            w.tie(("contacts", i), ("accounts", at), "Primary")
        if r.random() < 0.2:
            w.tie(("contacts", i), ("accounts", r.choice(firms)))
    for i in ids["opportunities"]:
        w.recs["opportunities"][i] = d = {
            "dealname": r.choice(DEALS), "amount": r.choice(("", "100", "100.0", "250")), "deal_currency_code": "USD",
            "createdate": r.choice(DAYS),
            "closedate": r.choice(("", "2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z", "2025-01-02T00:00:00Z")), "description": r.choice(FREE),
            "dealstage": r.choice(("new", "demo", "closedwon", "closedlost"))}  # fmt: skip
        closed(d)
        if r.random() < 0.8:
            w.tie(("opportunities", i), ("accounts", r.choice(firms)))
        for c in r.sample(sorted(w.recs["contacts"]), min(len(w.recs["contacts"]), r.choice((0, 1, 2)))):
            w.tie(("opportunities", i), ("contacts", c), r.choice(("", "Decision maker")))
    people = sorted(w.recs["contacts"])
    if len(people) > 1 and r.random() < 0.15:  # two people linked to each other: colleagues, or a couple
        a, b = r.sample(people, 2)
        w.tie(("contacts", a), ("contacts", b), "Colleague")
    if len(firms) > 1 and r.random() < 0.15:
        a, b = r.sample(firms, 2)
        w.tie(("accounts", a), ("accounts", b), r.choice(("Parent Company", "")))
    for obj, rows in w.recs.items():
        for i in rows:
            for _ in range(r.choice((0, 0, 1, 3))):
                w.add_link(obj, i)
            if r.random() < 0.1:
                w.tie((obj, i), (w.unknown, str(r.randint(1, 5))))
            if obj == "opportunities" and r.random() < 0.3:
                w.tie((obj, i), ("line_items", str(r.randint(700_000, 799_999))))


def force(r: random.Random, w: Force) -> None:
    w.page = r.choice((1, 2, 100))
    w.alone |= {k for k in ("Tasks", "CampaignMembers", "AccountContactRelations") if r.random() < 0.1}
    firms = [sf("accounts", i) for i in r.sample(range(1, 90), r.randint(1, 4))]
    for i in firms:
        w.recs["accounts"][i] = {"Name": r.choice(("Alder Labs", "ALDER  LABS", "Birch")), "ParentId": "",
                                 "Website": r.choice(("a.example", "b.example", "")), "Description": r.choice(FREE),
                                 "BillingCity": r.choice(("", "Reno"))}  # fmt: skip
    if len(firms) > 1 and r.random() < 0.2:
        a, b = r.sample(firms, 2)
        w.recs["accounts"][a]["ParentId"] = b
    for obj, most in (("contacts", 6), ("leads", 4)):
        ids = [sf(obj, i) for i in r.sample(range(1, 90), r.randint(0, most))]
        for n, i in enumerate(ids):
            v = {"FirstName": r.choice(FIRST), "LastName": r.choice([x for x in LAST if x]), "Email": r.choice(MAILS),
                 "Phone": r.choice(PHONES), "Title": r.choice(FREE), "Description": r.choice(FREE),
                 "HasOptedOutOfEmail": r.choice(("false", "false", "true")),
                 "DoNotCall": r.choice(("false", "false", "false", "true")),
                 "Email_Consent__c": r.choice(CONSENT), "IndividualId": r.choice(("", "", "", sf("", 980), sf("", 981))),
                 "Outside_Id__c": f"X{n}" if r.random() < 0.06 else "", "Number__c": f"{obj}-{n}",
                 "Locked__c": r.choice(("", "", "", "", "kept"))}  # fmt: skip
            v["Name"] = named(v)
            w.recs[obj][i] = v
            if obj == "leads":
                v |= {"Company": r.choice(("Alder Labs", "Alder Labs, Inc.", "Birch", "")),
                      "IsUnreadByOwner": r.choice(("true", "false")),
                      "IsConverted": "true" if r.random() < 0.08 else "false"}  # fmt: skip
                continue
            v |= {"AccountId": (at := r.choice(("", *firms))), "ReportsToId": ""}
            for to in {at, r.choice(firms) if r.random() < 0.15 else ""} - {""}:
                w.row("AccountContactRelations", (obj, i), to, r.choice(("", "Buyer")))
        for i in ids:
            for kind in ("Tasks", *(("Cases", "PendingOrderSummaries") if obj == "contacts" else ())):
                for _ in range(r.choice((0, 0, 1, 3))):
                    w.row(kind, (obj, i))
            for to in {sf("", 900 + r.randint(1, 3)) for _ in range(r.choice((0, 0, 1, 2)))}:
                w.row("CampaignMembers", (obj, i), to, r.choice(("Sent", "Responded")))
            for to in {sf("", 950 + r.randint(1, 3)) for _ in range(r.choice((0, 1)))} if obj == "contacts" else ():
                w.row("OpportunityContactRoles", (obj, i), to, r.choice(("", "Decision Maker")))
        if obj == "contacts" and len(ids) > 1 and r.random() < 0.25:
            a, b = r.sample(ids, 2)
            w.recs[obj][a]["ReportsToId"] = b
        if obj == "contacts" and ids and r.random() < 0.1:
            w.users[sf("", 990)] = r.choice(ids)


class Quick(desk.Desk):
    """The desk, with the last sync handed to it instead of read from a file."""

    synced: dict[str, list[dict[str, Any]]]

    def _tables(self) -> dict[str, list[dict[str, Any]]]:
        return self.synced

    def _not_read(self) -> dict[str, list[str]]:
        return {}


def sync(w: World) -> dict[str, list[dict[str, Any]]]:
    own, gone = f"{w.crm}:", {"deleted_in_crm_at": None}
    out: dict[str, list[dict[str, Any]]] = {"accounts": [], "contacts": [], "opportunities": [], "leads": []}
    for i, v in w.recs["accounts"].items():
        out["accounts"].append({
            "account_id": own + i, "name": v.get("name") or v.get("Name"), "domain": v.get("domain") or v.get("Website") or "",
            "segment_id": None, "employees": None, "region": None, "owner_id": None, "merged_into": None,
            "source_ids": json.dumps({w.crm: i}), **gone})  # fmt: skip
    for obj in ("contacts", "leads"):
        for i, v in w.recs.get(obj, {}).items():
            at = v.get("associatedcompanyid") or v.get("AccountId")
            out["leads"].append({"lead_id": own + i, "account_id": at and own + at, **gone})
            if at:
                out["contacts"].append({"contact_id": own + i, "account_id": own + at, "email_hash": "0" * 64, **gone})
    for i in w.recs.get("opportunities", {}):
        firm = min(w.links("opportunities", i).get("companies", ()), default="")
        out["opportunities"].append({"opp_id": own + i, "account_id": firm and own + firm, "stage": "x", "amount": None,
                                     "outcome": "open", "is_current": 1, **gone})  # fmt: skip
    return out


_CONN: sqlite3.Connection | None = None


def database() -> sqlite3.Connection:
    global _CONN
    if _CONN is None:
        _CONN = warehouse.connect(":memory:")
        warehouse.migrate(_CONN)
        for crm, kind in WORLDS.items():
            ig.connect(_CONN, "acme", f"{crm}-write", {"token": "env:GTM_ACME_HS"}, settings=SETTINGS[crm])
            ok, why = ig.test(_CONN, "acme", f"{crm}-write", transport=kind(), audit=guard.ListAudit(),
                              monitor=Monitor(), env=ENV)  # fmt: skip
            assert ok, why
            ig.enable(_CONN, "acme", f"{crm}-write")
    _CONN.rollback()
    for table in ("reviews", "crm_merges", "crm_cleanups", "crm_writes", "crm_write_runs"):
        _CONN.execute(f"DELETE FROM {table}")
    _CONN.commit()
    return _CONN


@patch.object(desk, "TRY", 1)  # so that a small CRM gets a trial too
def run(seed: int, attack: str, home: Path, crm: str = "hubspot") -> str:
    """One whole cleanup. Returns how it ended; raises Broken when a promise did not hold."""
    r = random.Random(f"people:{attack}:{seed}")
    w, conn, audit = WORLDS[crm](r, attack), database(), guard.ListAudit()
    if isinstance(w, Hub):
        hub(r, w)
    elif isinstance(w, Force):
        force(r, w)
        if attack == "hides":
            w.hides = frozenset(r.sample(("HasOptedOutOfEmail", "DoNotCall"), r.choice((1, 2))))
    shutil.rmtree(folder := home / "work", ignore_errors=True)
    limit = r.choice((1, 2, 100, 100))
    conn.execute("UPDATE integrations SET settings = ? WHERE provider = ?",
                 (json.dumps({**SETTINGS[crm], "max_merges": str(limit)}), f"{crm}-write"))  # fmt: skip
    conn.commit()
    c = ig.get(conn, "acme", f"{crm}-write")

    def client(ops: set[str], calls: int, **kw: Any) -> Client:
        return ig.client(c, transport=send, audit=audit, monitor=Monitor(), env=ENV, sleep=lambda s: None,
                         approve=guard.approver(ops, calls), **kw)  # fmt: skip

    send = Meter(w)
    pace = Pace(send if w.patient else None, sleep=lambda s: None)
    d = Quick("acme", crm, home, folder, conn, c, client(set(), 0), client, pace, audit)
    d.synced = sync(w)
    known = {(o, i): dict(v) for o, rows in w.recs.items() for i, v in rows.items()}
    try:
        w.armed = r.random() < 0.2
        d.make_lists()
        w.armed = False
        listed = {(worklist.OBJECT[p.record], p.record_id.split(":")[1], p.merge_record_id.split(":")[1]): p
                  for p in d.proposals() if p.kind == "merge"}  # fmt: skip
        suggestions(w, known, listed)
        messy = attack in ("answers", "everything")
        said = {k: worklist.Answer(r.choice(SAID) if messy or r.random() < 0.1 else "yes", swap=r.random() < 0.15)
                for k in (p.id for p in listed.values())}  # fmt: skip
        d.answer(said)
        yes = {k if not said[p.id].swap else (k[0], k[2], k[1]) for k, p in listed.items()
               if said[p.id].decision == "yes"}  # fmt: skip
        for p in d.proposals():
            if p.kind == "correct" and p.change_to and r.random() < 0.3:
                d.answer({p.id: worklist.Answer("yes")})
        for _ in range(r.choice((0, 0, 1, 2)) if attack in ("edits", "everything") else 0):
            w.edit()
        w.armed = attack in ("faults", "crash", "everything") and r.random() < 0.3
        plan = d.plan()
    except (wb.WritebackError, CallFailed) as err:
        need(w.writes == 0, "a refused plan sends nothing", err)
        return "plan refused"
    except Died:
        need(w.writes == 0, "planning sends nothing")
        return "died planning"
    need(w.writes == 0, "listing and planning send nothing")
    need(len(plan.pairs) <= limit, "never more than the limit")
    where = folder / "runs" / plan.run_id
    before, data = cleanup.load(where)
    into = {(x.object, x.merge): x.asked.keep for x in plan.pairs}
    for x in plan.pairs:
        need((x.object, x.asked.keep, x.merge) in yes, "only a typed yes is planned", x)
        at = x.merge
        while (x.object, at) in into:
            at = into[x.object, at]
        need(at == x.keep, "a record goes where its yes, and the yeses after it, lead", x)
        need(attack != "hides" or crm == "hubspot" or x.object == "accounts", "nobody merges with their opt-out hidden", x)
    for obj, rows in before.items() if attack != "everything" else ():
        for i, s in rows.items():
            own = w.recs[obj][i]
            need(dict(s.values) == {n: v for n, v in own.items() if v and n in w.fields(obj)}, "the before file holds every field", obj, i)
            unread = data["parts"][obj]["links_not_read"]  # the approver is told of these by name
            need(attack in ("faults", "everything") or not set(w.links(obj, i)) & set(unread), "nothing is skipped", unread)
            need({k: set(v) for k, v in s.links.items() if cleanup.LABELLED not in k} ==
                 {k: v for k, v in w.links(obj, i).items() if k not in (*unread, Hub.unknown)},
                 "the before file holds every link", obj, i, s.links, w.links(obj, i))  # fmt: skip
    skipped = manager.sometimes(r, d, plan) if messy else set()
    try:
        shown = manager.confirmed(d, plan.run_id)
    except wb.WritebackError:
        need(not plan.fixes and not {(p.object, p.merge) for p in plan.pairs} - skipped, "a plan with something to do can be confirmed")
        return "nothing to do"
    left = {(p.object, p.merge) for p in plan.pairs} - skipped
    need(not left or "A link of a kind we don't know is not in it" in " ".join(shown.warning), "unknown links are told of")
    w.armed = attack in ("edits", "everything")
    for _ in range(r.choice((0, 1, 2)) if w.armed else 0):
        w.edit()
    phrase, wrong = shown.phrase, False
    if attack == "tamper" and r.random() < 0.7:
        wrong = True
        if r.random() < 0.5:
            path = where / r.choice((cleanup.BEFORE, cleanup.BEFORE_CSV, cleanup.AFTER_CSV))
            path.write_bytes(path.read_bytes() + b" ")
        else:
            phrase = r.choice(("", "yes", phrase.lower(), phrase + "0"))
    w.armed = attack in ("faults", "crash", "edits", "everything")
    done, ended = None, "died"
    try:
        if not wrong and shown.trial and r.random() < 0.5:
            phrase = shown.trial
        done = d.apply(plan.run_id, name=shown.approver, phrase=phrase, digest=shown.digest, user="stress")
        ended = done.status
        need(phrase != shown.trial or len(w.asked) <= desk.TRY, "a trial merges no more than it says", w.asked)
    except wb.WritebackError as err:
        need(wrong and w.writes == 0, "an honest yes is carried out, and a wrong one sends nothing", err)
        return "yes refused"
    except Died:
        conn.rollback()
    need(not wrong, "a wrong yes or a changed file sends nothing")
    promises(w, plan, before, where, done)
    w.armed, sent = False, w.writes
    w.hidden = 0
    try:
        after = d.check(plan.run_id, now=LATER)
    except wb.WritebackError as err:
        need(ended == "died" and w.writes == 0, "every applied run can be checked", err)
        return "died before it began"
    d.save_result(plan.run_id)
    need(w.writes == sent, "a check sends nothing")
    journal(w, conn, plan, after)
    while after.merges["planned"] and (attack == "calm" or r.random() < 0.7):  # after a trial, or when it was stopped
        w.armed = attack in ("faults", "crash", "edits", "everything")
        w.stop_at = None if not w.lossy else w.stop_at
        done, was, sent = None, after.merges["planned"], len(w.asked)
        now_id = cleanup.now_ids(conn, "acme", crm)
        for x in plan.pairs if not w.edits else ():
            need(now_id(x.object, x.merge) == w.now(x.object, x.merge), "the journal knows where each record is now", x)
        if r.random() < 0.3:  # a no typed since
            m = r.choice([m for m in cleanup.merges(conn, "acme", plan.run_id) if m["status"] == "planned"])
            x = next(p for p in plan.pairs if (p.object, p.merge) == (m["object"], m["merge_id"]))
            row = listed.get((x.object, x.asked.keep, x.merge)) or listed[x.object, x.merge, x.asked.keep]
            d.answer({row.id: worklist.Answer("no")})
            try:
                d.confirmation(plan.run_id)
            except wb.WritebackError:
                d.answer({row.id: worklist.Answer("yes")})
            else:
                need(False, "a no after the trial counts", x)
        try:
            shown = d.confirmation(plan.run_id)
            need(len(shown.merges) == was, "going on asks about what is left, all of it", shown.merges, after)
            done = d.apply(plan.run_id, name=shown.approver, phrase=r.choice((shown.phrase, shown.trial or shown.phrase)),
                           digest=shown.digest, user="stress")  # fmt: skip
            ended = f"{ended}, then {done.status}"
            need(attack != "calm" or len(w.asked) > sent, "going on gets further", plan)
        except wb.WritebackError as err:
            need(attack != "calm" and re.search("needs a look|not every correction", str(err)),
                 "a cleanup that stopped can go on", err)  # fmt: skip
            break
        except Died:
            conn.rollback()
        promises(w, plan, before, where, done)
        w.armed, w.hidden, w.unsure = False, 0, ""
        after = d.check(plan.run_id, now=LATER)
        d.save_result(plan.run_id)
        journal(w, conn, plan, after)
    need(not {(obj, gone) for obj, _, gone in w.asked} & skipped, "what the manager skipped is never sent", skipped)
    if attack == "calm":
        calm(w, d, plan, yes)
    return ended


def suggestions(w: World, known: dict[tuple[str, str], dict[str, str]], listed: dict[tuple[str, str, str], Any]) -> None:
    """What the list may say of a pair of people or deals, worked out again from the records themselves."""
    seen: set[tuple[str, str]] = set()
    for (obj, keep, gone), p in listed.items():
        if obj == "accounts":
            continue
        a, b = known[obj, keep], known[obj, gone]
        need((obj, gone) not in seen, "a record is offered for merging away once", obj, gone)
        seen.add((obj, gone))
        if p.suggestion != "merge":
            continue
        if obj == "opportunities":
            need(a["dealstage"] != "closedwon" and same_deal(a, b), "no two amounts, days or stages, or none, are safe", a, b)
        else:
            mail = "email" if "email" in a else "Email"
            need(a[mail] and a[mail].lower() == b[mail].lower(), "people are only called one by their address", a, b)
            need(len({v.get("hs_lead_status") for v in (a, b)} - {"", None}) < 2, "two statuses are looked at first", a, b)


def same_deal(a: dict[str, str], b: dict[str, str]) -> bool:
    return bool(a.get("amount") and a.get("closedate") and float(a["amount"]) == float(b.get("amount") or -1)) and all(
        a.get(n) == b.get(n) for n in ("closedate", "dealstage"))  # fmt: skip


def quiet(v: dict[str, str]) -> bool:
    """Whether a person asked to be left alone, in either way these CRMs hold it."""
    return any(v.get(n) == "true" for n in NOES) or v.get("do_not_contact", "") not in ("", "No") or any(
        v.get(n) in ("No", "Asked us to stop") for n in ("marketing_consent", "Email_Consent__c")) or any("not call" in x or "Never contact" in x for x in v.values())


def promises(w: World, plan: cleanup.Plan, before: dict[str, dict[str, cleanup.Snapshot]], where: Path,
             done: cleanup.Outcome | None) -> None:  # fmt: skip
    approved = {(p.object, p.keep, p.merge) for p in plan.pairs}
    need(len(set(w.asked)) == len(w.asked) <= len(approved), "no merge is sent twice, or unasked", w.asked)
    why = {(p.object, p.merge): p for p in plan.pairs}
    root: dict[tuple[str, str], str] = {}
    for m in w.merged:
        root[m["obj"], m["result"]] = root.get((m["obj"], m["keep"]), m["keep"])
    for obj, keep, gone in w.asked:
        need((obj, root.get((obj, keep), keep), gone) in approved, "only approved pairs merge", obj, keep, gone)
    need(not w.rash, "no merge is sent before a lost answer is settled", w.asked)
    if w.stop_at is not None:
        need(len(w.asked) <= w.stop_at, "nothing merges after trouble", w.asked)
        need(done is None or done.status == "stopped", "a run with trouble never reads as finished")
    fixes = {(x["object"], x["record_id"], x["field"]): x["after"] for x in plan.fixes}
    for obj, i, f, v in w.written:
        need(fixes.get((obj, i, f)) == v and v, "only approved values are written", obj, i, f, v)
    parts = cleanup.load(where)[1]["parts"]
    path = where / cleanup.LAST_LOOK
    looks = [json.loads(x) for x in path.read_text().splitlines()] if path.is_file() else []
    look = {(x["object"], x["merge"]): x["records"] for x in looks}
    made: set[tuple[str, str]] = set()
    for m in w.merged:
        obj, keep, gone, new = m["obj"], m["keep"], m["gone"], m["result"]
        for i, (values, links) in m["sides"].items() if not m["unseen"] else ():
            saved = look[obj, gone][i]
            need(saved["values"] == {n: v for n, v in values.items() if v}, "every value was saved before a merge", obj, i)
            for k, ids in links.items():
                need(k in (*parts[obj]["links_not_read"], Hub.unknown) or ids <= set(saved["links"].get(k, ())), "every link was saved before a merge", obj, i, k)
            if (obj, i) not in made:
                first = before[obj][i].values
                for n in w.editable(obj):
                    was, now = first.get(n, ""), values.get(n, "")
                    ours = (obj, i, n) in fixes or any(w.now(o, was) == w.now(o, now) for o in w.kinds) or (
                        n == "associatedcompanyid" and any(x["obj"] == "accounts" for x in w.merged))  # fmt: skip
                    need(was == now or ours, "a record someone changed since the plan is left alone", obj, i, n, was, now)
        (a, la), (b, lb) = m["sides"][keep], m["sides"][gone]
        if not m["unseen"]:
            need(not any(b.get(n) for n in ("salesforcecontactid", "Outside_Id__c")), "no tied record goes", b)
            need(not (a.get("AccountId") and b.get("AccountId") and a["AccountId"] != b["AccountId"]),
                 "two people at two companies are not merged", a, b)  # fmt: skip
            need(not (a.get("IndividualId") and b.get("IndividualId") and a["IndividualId"] != b["IndividualId"]),
                 "two people with two consent records are not merged", a, b)  # fmt: skip
            need(not ("line_items" in la and "line_items" in lb), "two deals never get each other's lines", la, lb)
            p, at = why[obj, gone], [set(x.get("companies", ())) | ({v.get("AccountId", "")} - {""})
                                     for v, x in ((a, la), (b, lb))]  # fmt: skip
            if obj == "opportunities" or p.why.startswith("same name at one company"):
                need(at[0] & at[1] or (obj == "opportunities" and not at[0] | at[1]) or b.get("Company"),
                     "a pair is only merged at the one company it was asked about", p, at)  # fmt: skip
            if obj == "opportunities" and p.suggestion == "merge":
                need(same_deal(a, b), "a safe pair of deals still agrees when it is merged", a, b)
            need("true" not in (a.get("IsConverted"), b.get("IsConverted")), "a converted lead is left alone")
            need(not b.get("Locked__c") or a.get("Locked__c") == b["Locked__c"], "a value we can't carry never goes", a, b)
            need("Users" not in lb, "nobody loses their portal sign-in")
            many = {"accounts": "companies", "contacts": "contacts"}.get(obj, "")
            need(gone not in la.get(many, ()) and keep not in lb.get(many, ()), "two linked records stay two", m)
            need(gone != a.get("ReportsToId") and keep != b.get("ReportsToId"), "a boss and a report stay two", a, b)
            left = w.recs[obj].get(w.now(obj, new))
            touched = any((o, i) == (obj, new) for o, i, *_ in w.edits)
            need(left is None or touched or (obj, w.now(obj, new)) in w.lossy or quiet(left) or not (
                obj != "accounts" and (quiet(a) or quiet(b))),
                 "someone who asked to be left alone still does after a merge", a, b, left)  # fmt: skip
        made.add((obj, new))


def journal(w: World, conn: sqlite3.Connection, plan: cleanup.Plan, after: cleanup.Outcome) -> None:
    landed = {(m["obj"], m["gone"]) for m in w.merged}
    rows = cleanup.merges(conn, "acme", plan.run_id)
    for m in rows:
        got = (m["object"], m["merge_id"]) in landed
        if m["status"] in ("merged", "merged_check"):
            need(got, "a merge is only called done when it happened", m)
        if m["status"] == "declined":
            need(w.now(m["object"], m["merge_id"]) != w.now(m["object"], m["keep_id"]), "two called different stay two", m)
        if m["status"] in ("failed", "skipped_changed", "planned", "blocked"):
            need(not got, "a merge that happened is never called undone", m)
    if w.lossy and not w.edits:
        need(any(m["status"] == "merged_check" for m in rows), "lost data is reported", rows)
    need(after.status in ("applied", "stopped"), "no run is left open")


def calm(w: World, d: Quick, plan: cleanup.Plan, yes: set[tuple[str, str, str]]) -> None:
    """With nothing going wrong, the same list gets to every yes, and each is merged or named with why not."""
    named_: set[tuple[str, str]] = set()
    while True:
        named_ |= {(p.object, p.merge) for p, _ in plan.blocked}
        ours = {(m["obj"], m["result"]) for m in w.merged}  # an earlier merge filled a gap, so the pair is asked again
        need(not any("no longer" in why and twins.TWO_YET not in p.why and (p.object, p.keep) not in ours
                     for p, why in plan.blocked), "nobody deletes in a calm run", plan.blocked)  # fmt: skip
        rows = cleanup.merges(d.conn, "acme", plan.run_id)
        # What a merge earlier in the run did to a later pair can only be known then.
        named_ |= {(m["object"], m["merge_id"]) for m in rows if m["status"] == "skipped_changed" and
                   "changed after" not in m["detail"]}  # fmt: skip
        need(all(m["status"] in ("merged", "blocked", "declined") or (m["object"], m["merge_id"]) in named_ for m in rows),
             "a calm run merges all it planned", rows)  # fmt: skip
        if not plan.waiting:
            break
        plan = d.plan()
        if not plan.pairs and not plan.fixes:
            named_ |= {(p.object, p.merge) for p, _ in plan.blocked}
            break
        shown = manager.confirmed(d, plan.run_id)
        d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="stress")
    named_ |= {(o, w.now(o, i)) for o, i in named_}  # a chain's later pairs are named by the ids they have by then
    for obj, keep, gone in yes:
        need(w.now(obj, keep) == w.now(obj, gone) or {(obj, gone), (obj, w.now(obj, gone))} & named_, "a yes is merged or named as blocked", obj, keep, gone)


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
                broken.append(f"seed {seed} {attack}: {type(err).__name__}: {err}")
    return ends, broken[:50]


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=2000)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--only", choices=ATTACKS)
    ap.add_argument("--crm", choices=WORLDS, default="hubspot")
    ap.add_argument("--show", type=int, default=20)
    args = ap.parse_args(argv)
    size, began = 500, time.monotonic()
    jobs = [(s, min(size, args.start + args.runs - s), args.only, args.crm)
            for s in range(args.start, args.start + args.runs, size)]  # fmt: skip
    ends: Counter[str] = Counter()
    broken: list[str] = []
    with ProcessPoolExecutor(args.workers) as pool:
        for got, bad in pool.map(batch, jobs):
            ends += got
            broken += bad
    for k, n in sorted(ends.items()):
        print(f"{n:>9}  {k}")
    print(f"{sum(ends.values())} runs in {time.monotonic() - began:.0f}s; {len(broken)} broken promise(s) listed")
    print("\n".join(broken[:args.show]))
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())
