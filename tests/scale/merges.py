"""Every duplicate in a 40,000-lead CRM merged by the real monthly cleanup, and every record checked afterwards.

    python -m tests.scale.merges [--seeds 1 2 3] [--leads 40000] [--crm hubspot]

The CRM is one of `old_crm`'s companies: the same company, person and deal kept 2, 3 or 4 times, cells missing or
disagreeing, and "leave me alone" on one copy that the others never heard of. The code under test lists the duplicates,
a careful approver says yes to those that are the same, tries a few, and one cleanup then merges all of them. Meanwhile
people edit records, the CRM runs out of calls for the day, and a call fails, is cut off or kills the program half way:
the same cleanup goes on. Then every record there ever was is looked up again, by code that shares nothing with the
cleanup. Nothing leaves this computer: both CRMs are fakes, and the hours it waits for one are only counted.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from itertools import pairwise
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import totals
from gtm_stack.core.client import Client, Monitor, Request, Response, TransientError
from gtm_stack.crm_writeback import cleanup, desk, review, review_page, worklist
from gtm_stack.crm_writeback.pace import Meter, Pace
from gtm_stack.data import warehouse
from tests.crm_writeback import manager
from tests.crm_writeback import people_stress as ps
from tests.crm_writeback.people_world import Force, Hub, Key, World, closed, named, sf
from tests.crm_writeback.stress import ENV, LATER, Died
from tests.scale import old_crm

LEADS = 40_000
LAST_LOOK = cleanup.LAST_LOOK
TROUBLE = ("503", "landed", "silent", "died", "died after", "429")
Links = set[tuple[str, str]]  # (kind of record, id)


class Trouble(World):
    """Counts merges, and on the chosen one fails the way a network, a CRM or a computer does."""

    plan: dict[int, str]
    tries = 0
    day = 0  # the calls it takes in a day; 0 is any number
    used, clock, over = 0, 0.0, 0.0

    def send(self, request: Request, timeout: float) -> Response:
        if self.day and self.clock >= self.over:
            self.used, self.over = 0, self.clock + 24 * 3600
        self.used += 1
        if self.day and self.used > self.day:
            return Response(429, {}, b"{}")
        resp = self.reply(request, timeout)
        if not self.day:
            return resp
        left = str(self.day - self.used)
        limit = ({"sforce-limit-info": f"api-usage={self.used}/{self.day}"} if self.crm == "salesforce" else
                 {"x-hubspot-ratelimit-daily": str(self.day), "x-hubspot-ratelimit-daily-remaining": left})  # fmt: skip
        return Response(resp.status, {**resp.headers, **limit}, resp.body)

    def wait(self, seconds: float) -> None:
        self.clock += seconds

    def reply(self, request: Request, timeout: float) -> Response:
        if not self.merge_asked(request):
            return super().send(request, timeout)
        self.tries += 1
        what = self.plan.get(self.tries, "")
        if what in ("landed", "silent", "died after"):
            super().send(request, timeout)
        if what.startswith("died"):
            raise Died
        if what == "silent":
            raise TransientError("network: reset")
        return Response({"429": 429}.get(what, 503), {}, b"{}") if what else super().send(request, timeout)


class BigHub(Trouble, Hub):
    """The same HubSpot, with each record's links kept beside it, so 100,000 links are not walked for each question."""

    page = 100

    def __init__(self) -> None:
        super().__init__()
        self.near: dict[Key, dict[Key, set[str]]] = defaultdict(dict)

    def tie(self, a: Key, b: Key, label: str = "") -> None:
        labels = self.near[a].setdefault(b, set())
        labels |= {label} - {""}
        self.near[b][a] = labels

    def _near(self, me: Key) -> Iterable[tuple[Key, set[str]]]:
        return list(self.near.get(me, {}).items())

    def join(self, obj: str, keep: str, gone: str, fill: Mapping[str, str]) -> str:
        self.edges = {}
        for me in ((obj, keep), (obj, gone)):
            for other, labels in self.near.pop(me, {}).items():
                self.edges[frozenset((me, other))] = labels
                self.near[other].pop(me, None)
        new = super().join(obj, keep, gone, fill)
        for pair, labels in self.edges.items():
            a, b = pair
            self.near[a][b] = self.near[b][a] = labels
        return new

    def drop_link(self, obj: str, i: str) -> bool:
        some = sorted(x for x in self.near[obj, i] if x[0] in self.leaves)
        for x in some[:1]:
            del self.near[obj, i][x], self.near[x][obj, i]
        return bool(some)


class BigForce(Trouble, Force):
    """The same Salesforce org, with an index on every field that points at a record."""

    page = 100
    points = ("AccountId", "ParentId", "ReportsToId")

    def __init__(self) -> None:
        super().__init__()
        self.at: dict[tuple[str, str], set[str]] = defaultdict(set)  # (field, id it names) -> records
        self.hung: dict[str, set[tuple[str, str]]] = defaultdict(set)  # id -> the rows that name it

    def index(self) -> None:
        for o in ("accounts", "contacts"):
            for i, v in self.recs[o].items():
                for f in self.points:
                    if v.get(f):
                        self.at[f, v[f]].add(i)
        for kind, rows in self.rows.items():
            for x, row in rows.items():
                for i in {row["of"], row["to"]} - {""}:
                    self.hung[i].add((kind, x))

    def _rows(self, obj: str, i: str, kind: str) -> dict[str, dict[str, str]]:
        if kind in ("Contacts", "ChildAccounts"):
            return {c: {} for c in self.at.get(("AccountId" if kind == "Contacts" else "ParentId", i), ()) if c in self.recs["contacts" if kind == "Contacts" else "accounts"]}
        some = {x: self.rows[k][x] for k, x in self.hung.get(i, ()) if k == kind and x in self.rows[k]}
        if (obj, kind) == ("accounts", "AccountContactRelations"):
            return {x: {**v, "to": v["of"]} for x, v in some.items() if v["to"] == i}
        return {x: v for x, v in some.items() if v["of"] == i}

    def join(self, obj: str, keep: str, gone: str, fill: Mapping[str, str]) -> str:
        # The base class walks every record and row. Show it the ones that name either of the two.
        whole, rows = self.recs, self.rows
        near = {i for f in self.points for x in (keep, gone) for i in self.at.get((f, x), ())} | {keep, gone}
        hung = self.hung[keep] | self.hung[gone]
        self.recs = {o: {i: some[i] for i in near if i in some} for o, some in whole.items()}
        self.rows = {k: {x: some[x] for kind, x in hung if kind == k and x in some} for k, some in rows.items()}
        went = dict(whole[obj][gone])
        try:
            super().join(obj, keep, gone, fill)
        finally:
            left, self.recs, self.rows = self.rows, whole, rows
        del whole[obj][gone]
        for kind, x in hung:
            if x in rows[kind] and x not in left[kind]:
                v = rows[kind].pop(x)
                for i in (v["of"], v["to"], keep, gone):
                    self.hung[i].discard((kind, x))
        self.hung[keep] |= self.hung.pop(gone)
        for f in self.points:
            self.at[f, keep] |= self.at.pop((f, gone), set())
            for to in (went.get(f, ""), keep):  # the record that went points at nothing now
                self.at[f, to].discard(gone)
            if to := whole[obj][keep].get(f, ""):  # the one that stays may have got it from the one that went
                self.at[f, to].add(keep)
        return keep


def _word(r: random.Random, *some: str) -> str:
    return r.choice(("", *some))


class Old:
    """The CRM, and who each of its records really is."""

    def __init__(self, seed: int, leads: int, name: str) -> None:
        self.r = r = random.Random(f"merges:{seed}")
        self.made = made = old_crm.make(seed, leads)
        self.crm = name
        self.w: Any = BigHub() if name == "hubspot" else BigForce()
        self.who: dict[Key, str] = {}  # each record -> the one company, person or deal it is about
        self.wants_quiet: set[Key] = set()
        self.next = 10**8
        self.new: dict[Key, str] = {}
        firms, people, flat, deals = (made.tables[f"{x}.csv"] for x in ("companies", "contacts", "expo-leads", "deals"))
        self.at: dict[str, list[str]] = defaultdict(list)  # a company -> the ids of its records here
        for n, row in enumerate(firms[1:]):
            c = dict(zip(old_crm.COMPANY, row, strict=True))
            who = made.who[row[0]]
            if who.startswith("junk"):  # two tests of one name at one address may be one; with no address nobody can say
                who += f" {c['Company Domain Name']}" if "." in c["Company Domain Name"] else f" {n}"
            self.firm(row[0], who, c)
        for who, i in [(v, i) for (o, i), v in self.who.items() if o == "accounts"]:
            self.at[who].append(i)
        self.home = {p.id: p.company.id for p in made.people}
        mail = {p.id: p.email for p in made.people}
        copies = Counter[str]()
        for n, row in enumerate(people[1:]):
            c = dict(zip(old_crm.CONTACT, row, strict=True))
            who = made.who[row[0]]
            if who.startswith("(") and "@" not in who.strip("@"):
                who = f"nobody {n}"
            copies[who] += 1
            # Every fourth person who is there twice is there up to four times.
            again = r.choice((1, 2)) if copies[who] == 2 and r.random() < 0.25 else 0
            for more in range(again + 1):
                self.person(row[0] if not more else self.id(), who, c, copies[who] + more, mail.get(who, ""))
            copies[who] += again
        for n, row in enumerate(flat[1:]):
            c = dict(zip(old_crm.LEAD, row, strict=True))
            for copy in range(r.choices((1, 2, 3, 4), (80, 12, 5, 3))[0]):
                self.lead(self.id(), f"lead {n}", c, copy)
        for row in deals[1:]:
            self.deal(dict(zip(old_crm.DEAL, row, strict=True)))
        self.ties()

    def id(self) -> str:
        self.next += 1
        return str(self.next)

    def put(self, obj: str, i: str, who: str, values: dict[str, str]) -> Key:
        i = i if self.crm == "hubspot" else sf(obj, i)
        self.w.recs[obj][i] = values
        self.who[obj, i] = who
        for _ in range(self.r.choice((0, 0, 1, 2))):
            self.w.tie((obj, i), ("notes", self.id())) if self.crm == "hubspot" else self.w.row("Tasks", (obj, i))
        return obj, i

    def firm(self, i: str, who: str, c: Mapping[str, str]) -> None:
        r, city = self.r, _word(self.r, "Reno", "Mesa", "Austin")
        if self.crm == "hubspot":
            self.put("accounts", i, who, {
                "name": c["Company name"].strip(), "domain": crm.domain(c["Company Domain Name"]), "city": city,
                "phone": _word(r, f"(415) 555-01{r.randrange(100):02}"), "createdate": f"{c['Create Date'][:10] or '2019-01-01'}T00:00:00Z",
                "lifecyclestage": _word(r, "lead", "customer")})  # fmt: skip
        else:
            self.put("accounts", i, who, {"Name": c["Company name"].strip() or "[not provided]", "Website": c["Company Domain Name"],
                                          "BillingCity": city, "ParentId": "", "Description": _word(r, "old account", "see notes")})  # fmt: skip

    def person(self, i: str, who: str, c: Mapping[str, str], copy: int, mail: str) -> None:
        """One record of a person. HubSpot holds an address once, so there the copies have another one or none."""
        r = self.r
        home = self.home.get(who) or self.made.who.get(c["Associated Company IDs (Primary)"], "")
        at = r.choice(self.at.get(home) or [""])
        no_mail, no_calls = c["Unsubscribed from all email"] == "true", c["Do Not Call"] == "Yes"
        if copy > 2:  # one only we made: it may be the only one that heard the no
            no_mail, no_calls = r.random() < 0.05, r.random() < 0.05
        address = c["Email"].strip() if "@" in c["Email"].strip("@ x") else ""
        phone = c["Phone Number"] if r.random() < 0.7 else ""  # a merge then fills it in, before the next copy goes in
        title = c["Job Title"] if copy == 1 else _word(r, c["Job Title"], "Owner")
        if r.random() < 0.2 and self.crm != "hubspot":
            address = ""
        if self.crm == "hubspot":
            if copy > 1:
                address = _word(r, f"{mail.partition('@')[0]}{copy}@mail.example" if mail else "")
            values = {"firstname": c["First Name"], "lastname": c["Last Name"], "email": address.lower(), "phone": phone,
                      "jobtitle": title, "company": "", "associatedcompanyid": at, "how_to_reach": _word(r, "by phone", "mornings"),
                      "lifecyclestage": _word(r, "lead", "customer"), "hs_email_optout": "true" if no_mail else "",
                      "do_not_contact": r.choice(("Yes", "2026-05-01", "asked us to stop")) if no_calls else "",
                      "hs_lead_status": r.choice(("", "", "", "NEW", "OPEN")), "createdate": "2020-01-01T00:00:00Z"}  # fmt: skip
        else:
            values = self.human(c["First Name"], c["Last Name"], address, phone, title, no_mail, no_calls)
            values |= {"AccountId": at, "ReportsToId": ""}
        self.quiet(self.put("contacts", i, who, values), no_mail or no_calls)

    def human(self, first: str, last: str, mail: str, phone: str, title: str, no_mail: bool, no_calls: bool) -> dict[str, str]:
        r = self.r
        v = {"FirstName": first, "LastName": last or "unknown", "Email": mail, "Phone": phone, "Title": title,
             "Description": _word(r, "met at expo", "by phone", "two\nlines"), "HasOptedOutOfEmail": str(no_mail).lower(),
             "DoNotCall": str(no_calls).lower(), "Email_Consent__c": "", "IndividualId": "", "Outside_Id__c": "",
             "Number__c": f"N-{self.id()}", "Locked__c": ""}  # fmt: skip
        return {**v, "Name": named(v)}

    def lead(self, i: str, who: str, c: Mapping[str, str], copy: int) -> None:
        r = self.r
        first, _, last = c["Full Name"].rpartition(" ")
        no_mail = (c["Unsubscribed"] == "yes") if copy == 0 else r.random() < 0.05
        no_calls = r.random() < 0.05
        phone = c["Phone"] or f"(415) 555-01{int(who.split()[1]) % 100:02}"
        if self.crm == "hubspot":
            values = {"firstname": first, "lastname": last, "email": c["Email"] if copy == 0 else "", "phone": phone,
                      "jobtitle": c["Job Title"] if r.random() < 0.7 else "", "company": c["Company"], "associatedcompanyid": "",
                      "how_to_reach": "", "lifecyclestage": "lead", "hs_email_optout": "true" if no_mail else "false",
                      "do_not_contact": "Yes" if no_calls else "", "hs_lead_status": "", "createdate": "2021-01-01T00:00:00Z"}  # fmt: skip
            self.quiet(self.put("contacts", i, who, values), no_mail or no_calls)
        else:
            values = self.human(first, last, c["Email"], phone if r.random() < 0.7 else "",
                                c["Job Title"] if r.random() < 0.7 else "", no_mail, no_calls)  # fmt: skip
            values |= {"Company": c["Company"], "IsUnreadByOwner": r.choice(("true", "false")), "IsConverted": "false"}
            self.quiet(self.put("leads", i, who, values), no_mail or no_calls)

    def quiet(self, me: Key, no: bool) -> None:
        if no:
            self.wants_quiet.add(me)

    def deal(self, c: Mapping[str, str]) -> None:
        if self.crm != "hubspot":  # Salesforce has no way to merge two of them
            return
        amount = "".join(x for x in c["Amount"] if x.isdigit() or x == ".")
        d = {"dealname": c["Deal Name"], "amount": amount, "deal_currency_code": "USD", "createdate": "2020-01-01T00:00:00Z",
             "closedate": c["Close Date"] and f"{c['Close Date'][:10]}T00:00:00Z", "description": _word(self.r, "by phone"),
             "dealstage": c["Deal Stage"].lower().replace(" ", "")}  # fmt: skip
        closed(d)
        me = self.put("opportunities", c["Record ID"], c["Deal Name"], d)
        self.w.tie(me, ("accounts", c["Associated Company IDs (Primary)"]))

    def ties(self) -> None:
        r, w = self.r, self.w
        staff: dict[str, list[str]] = defaultdict(list)
        for i, v in w.recs["contacts"].items():
            at = v.get("associatedcompanyid") or v.get("AccountId")
            if at:
                staff[at].append(i)
                if self.crm == "hubspot":
                    w.tie(("contacts", i), ("accounts", at), "Primary")
                else:
                    w.row("AccountContactRelations", ("contacts", i), at)
        if self.crm == "hubspot":
            for i in w.recs["opportunities"]:
                for at in w.links("opportunities", i).get("companies", ()):
                    if staff[at]:
                        w.tie(("opportunities", i), ("contacts", r.choice(staff[at])), _word(r, "Decision maker"))
            return
        for some in staff.values():
            if len(some) > 2 and r.random() < 0.3 and self.who["contacts", some[0]] != self.who["contacts", some[1]]:
                w.recs["contacts"][some[0]]["ReportsToId"] = some[1]
        for obj in ("contacts", "leads"):
            for i in w.recs[obj]:
                for to in r.sample(range(900, 910), r.choice((0, 0, 1, 2))):
                    w.row("CampaignMembers", (obj, i), sf("", to), "Sent")
                if obj == "contacts" and r.random() < 0.2:
                    w.row("OpportunityContactRoles", (obj, i), sf("", 950 + r.randrange(40)))
                    w.row("Cases", (obj, i))
        w.index()

    def linked(self, obj: str, i: str) -> Links:
        """What a record is linked to now, each by the kind and id it has today."""
        back = {v: k for k, v in self.w.kinds.items()} | {"Contacts": "contacts", "people reporting to them": "contacts"}
        out: Links = set()
        for kind, ids in self.w.links(obj, i).items():
            if (obj, kind) == ("accounts", "AccountContactRelations"):  # by who it is, not by the row that says so
                ids = {v["to"] for v in self.w._rows(obj, i, kind).values()}
                out |= {(kind, self.w.now("contacts", x)) for x in ids}
            elif (obj, kind) == ("contacts", "AccountContactRelations"):
                out |= {(kind, self.w.now("accounts", x)) for x in ids}
            else:
                k = back.get(kind, "accounts" if kind == "companies" else kind)
                out |= {(kind, self.w.now(k, x)) for x in ids}
        return out


class Cleanup:
    """The whole CRM through as many monthly cleanups as it takes: one for all it can see, and one more for what that
    brought to light."""

    def __init__(self, seed: int, leads: int, name: str, folder: Path) -> None:
        self.old, self.folder, self.seed = Old(seed, leads, name), folder, seed
        self.w, self.r = self.old.w, random.Random(f"approver:{seed}")
        self.wrong: list[str] = []
        self.count: Counter[str] = Counter()
        self.times: Counter[str] = Counter()
        self.why: dict[frozenset[Key], str] = {}  # a pair that is one, and why the cleanup would not merge it
        self.want: dict[Key, dict[str, str]] = {(o, i): dict(v) for o, some in self.w.recs.items() for i, v in some.items()}
        self.links = {k: self.old.linked(*k) for k in self.want}
        self.edited: set[str] = set()  # everyone of whom staff edited a record
        self.touched: set[Key] = set()  # records a merge had a part in, up to merge number `saw`
        self.saw = 0
        self.w.day = max(2_000, leads * {"hubspot": 6, "salesforce": 2}[name])  # so the calls of a day run out
        self.w.plan = {n: TROUBLE[k % len(TROUBLE)] for k, n in enumerate(range(20, 10**6, 700 if leads > 9000 else 60))}

    def need(self, ok: object, promise: str, *seen: object) -> None:
        if not ok:
            self.count[f"WRONG {promise}"] += 1
            self.wrong.append(f"seed {self.seed} {self.old.crm}: {promise}" + (f": {seen!r}"[:400] if seen else ""))

    def timed(self, name: str, work: Any, /, *a: Any, **k: Any) -> Any:
        start = time.monotonic()
        try:
            return work(*a, **k)
        finally:
            self.times[name] += time.monotonic() - start  # type: ignore[assignment]
            self.count[f"{name}, times"] += 1

    def whose(self, obj: str, i: str) -> set[str]:
        """Everyone whose records are in this one by now."""
        return self.inside.get((obj, i)) or {self.old.who[obj, i]}

    def desk(self, conn: sqlite3.Connection) -> ps.Quick:
        name, audit = self.old.crm, guard.ListAudit()
        c, meter = ig.get(conn, "acme", f"{name}-write"), Meter(self.w)

        def client(ops: set[str], calls: int, **kw: Any) -> Client:
            return ig.client(c, transport=meter, audit=audit, monitor=Monitor(), env=ENV, sleep=lambda s: None,
                             approve=guard.approver(ops, calls), **kw)  # fmt: skip

        return ps.Quick("acme", name, self.folder, self.folder / "work", conn, c, client(set(), 0), client,
                        Pace(meter, sleep=self.w.wait), audit)  # fmt: skip

    def run(self) -> None:
        conn = warehouse.connect(self.folder / "warehouse.db")
        warehouse.migrate(conn)
        name = self.old.crm
        ig.connect(conn, "acme", f"{name}-write", {"token": "env:GTM_ACME_HS"},
                   settings={**ps.SETTINGS[name], "max_merges": "all"})  # fmt: skip
        ok, why = ig.test(conn, "acme", f"{name}-write", transport=self.w, audit=guard.ListAudit(), monitor=Monitor(), env=ENV)
        assert ok, why
        ig.enable(conn, "acme", f"{name}-write")
        self.inside: dict[Key, set[str]] = {}
        for _ in range(12):
            d, before = self.desk(conn), len(self.w.merged)
            self.w.over = 0.0  # a month later: a new day's calls
            d.synced = self.timed("read the CRM", self.synced)
            self.timed("make the lists", d.make_lists)
            self.answer(d)
            self.merge(d)
            self.count["lists"] += 1
            if len(self.w.merged) == before:
                break
        else:
            self.need(False, "the cleanups come to an end")
        self.timed("add up the results", self.results, conn)
        conn.close()
        self.count["hours it waited for the CRM (not really waited here)"] = round(self.w.clock / 3600)
        self.timed("check every record", self.check)

    def results(self, conn: sqlite3.Connection) -> None:
        """The results screen counts the merges the CRM really made, but for those it says are still to be checked."""
        did = Counter((f.what, f.object) for f in totals.build(conn, "acme", self.old.crm, self.folder).fixes.all)
        made, open_ = Counter(obj for obj, _ in self.gone()), sum(n for (what, _), n in did.items() if what == "unsure")
        said = {obj: did["merged", obj] for obj in made}
        self.need(sum(said.values()) + open_ >= sum(made.values()) and all(said[o] <= made[o] for o in made)
                  and sum(n for (what, _), n in did.items() if what == "merged") == sum(said.values()),
                  "the results screen counts the merges that were made", said, made, open_)  # fmt: skip
        self.count["duplicates merged, by the results screen"] = sum(said.values())

    def synced(self) -> dict[str, list[dict[str, Any]]]:
        out = ps.sync(self.w)
        for a in out["accounts"]:
            a["domain"] = crm.domain(a["domain"])
        return out

    def answer(self, d: ps.Quick) -> None:
        """A careful approver: yes to those that are one, no to the others."""
        said, self.inside = {}, defaultdict(set)
        for k, who in self.old.who.items():
            self.inside[k[0], self.w.now(*k)].add(who)
        asked = [p for p in d.proposals() if p.kind == "merge"]
        sides = Counter((p.record, x) for p in asked for x in (p.record_id, p.merge_record_id))
        for p in asked:
            obj = worklist.OBJECT[p.record]
            a, b = (x.split(":", 1)[1] for x in (p.record_id, p.merge_record_id))
            one = self.whose(obj, a) == self.whose(obj, b)
            self.need(one or p.suggestion != "merge", "a merge called safe joins one company, person or deal", obj,
                      self.w.recs[obj].get(a), self.w.recs[obj].get(b))  # fmt: skip
            self.count[f"asked: {'the same' if one else 'different'}, {p.suggestion}"] += 1
            said[p.id] = worklist.Answer(
                "yes" if one else "no", swap=self.r.random() < 0.05 and sides[p.record, p.record_id] == 1)
        self.timed("answer", d.answer, said)

    def edit(self, obj: str, i: str) -> None:
        """Someone at the business types something into a record."""
        f = self.r.choice(sorted(self.w.plain(obj)))
        self.count["edits by staff meanwhile"] += 1
        self.edited.add(self.old.who[obj, i])
        self.w.recs[obj][i][f] = v = f"edited {self.count['edits by staff meanwhile']}"
        self.want[obj, i][f] = v

    def staff(self, plan: cleanup.Plan) -> None:
        """Now and then someone edits a record no merge has touched yet: one that waits for its merge, or any other."""
        if self.r.random() > 0.02:
            return
        for m in self.w.merged[self.saw:]:
            self.touched |= {(m["obj"], m["keep"]), (m["obj"], m["gone"])}
        self.saw = len(self.w.merged)
        p = self.r.choice(plan.pairs)
        obj = self.r.choice(sorted(self.w.recs))
        for me in ((p.object, self.r.choice((p.keep, p.merge))), (obj, self.r.choice(list(self.w.recs[obj]) or [""]))):
            if me in self.want and me not in self.touched and me[1] in self.w.recs[me[0]]:
                self.edit(*me)

    def merge(self, d: ps.Quick) -> None:
        """One cleanup: a plan of every pair with a yes, a few to try, then the rest, going on after each stop."""
        try:
            plan = self.timed("plan every merge", d.plan)
        except wb.WritebackError as err:
            self.need("nothing to clean" in str(err), "a plan is only refused when nothing is left", err)
            return
        for p, why in plan.blocked:
            self.why[frozenset(((p.object, p.keep), (p.object, p.merge)))] = why
        yes = len(worklist.read(d.folder, self.old.crm)[0])
        self.need(len(plan.pairs) + len(plan.blocked) == yes, "one plan has every pair with a yes", len(plan.pairs), yes)
        left, most = len(plan.pairs), self.count["biggest cleanup, merges in one plan"]
        self.count["biggest cleanup, merges in one plan"] = max(most, left)
        if not left:
            return
        skipped = self.manager(d, plan)
        left = sum(m["status"] == "planned" for m in cleanup.merges(d.conn, "acme", plan.run_id))
        self.need(left <= len(plan.pairs) - len(skipped), "what the manager skipped has left the plan", left)
        trial = left > desk.TRY
        while left:
            try:
                shown = self.timed("show the last question", d.confirmation, plan.run_id)
            except wb.WritebackError as err:
                self.need("needs a look" in str(err), "a cleanup that stopped can go on", err)
                break
            self.need(len(shown.merges) == left, "the last question has every merge that is left", len(shown.merges), left)
            sent = self.w.tries
            try:
                done = self.timed("merge them", d.apply, plan.run_id, name=shown.approver, digest=shown.digest,
                                  phrase=shown.trial if trial else shown.phrase, user="stress",
                                  tell=lambda n, of: self.staff(plan))  # fmt: skip
                self.count[f"cleanup {done.status}"] += 1
                self.need(done.status != "applied" or not done.merges["planned"], "a finished cleanup left nothing")
            except Died:
                d.conn.rollback()
                self.count["cleanup died, and went on"] += 1
            self.need(not trial or self.w.tries - sent <= desk.TRY, "a trial merges no more than it says")
            after = self.timed("check the run", d.check, plan.run_id, now=LATER)
            self.need(trial or after.merges["planned"] < left, "each go gets further", left)
            left, trial = after.merges["planned"], False
        for m in cleanup.merges(d.conn, "acme", plan.run_id):
            if m["status"] in ("blocked", "declined"):
                continue
            self.count[f"merge {m['status']}"] += 1
            landed = m["status"] in ("merged", "merged_check")
            self.need(landed == ((m["object"], m["merge_id"]) in self.gone()), "the journal says what happened", m)
            if m["status"] == "skipped_changed":
                self.why[frozenset(((m["object"], m["keep_id"]), (m["object"], m["merge_id"])))] = m["detail"]
                self.need(self.excused(m), "a yes is only skipped for something our own merges didn't do", m)
        self.need(not skipped & self.gone(), "what the manager skipped is not merged", skipped & self.gone())
        self.timed("save the result", d.save_result, plan.run_id)

    def manager(self, d: ps.Quick, plan: cleanup.Plan) -> set[Key]:
        """They skip 1 in 50. The list still has a yes for each, so the next plan asks them again."""
        with manager.quick():
            asked, page = self.timed("write the manager's page", d.ask, plan.run_id, "Ray Pike")
        self.count["bytes of the biggest page"] = max(self.count["bytes of the biggest page"], page.stat().st_size)
        no = {i for i in range(len(plan.pairs)) if self.r.random() < 0.02}
        self.timed("read the manager's answer", d.hear, plan.run_id, manager.answer(page.read_text(encoding="ascii"), skip=no))
        self.count["merges the manager skipped"] += len(no)
        self.colors(plan, asked, manager.shown(page.read_text(encoding="ascii"))["items"])
        return {(asked.items[i][0], asked.items[i][1]) for i in no}

    def colors(self, plan: cleanup.Plan, asked: review.Review, items: Sequence[Mapping[str, Any]]) -> None:
        """On the manager's page, the records that end up as one have one number and one color, and nothing else has."""
        ends = {(p.object, p.merge): (p.object, p.keep) for p in plan.pairs}
        groups = [x["group"] for x in items]
        both = set(zip((ends[i[0], i[1]] for i in asked.items), groups, strict=True))
        self.need(len(both) == len(set(ends.values())) == len(set(groups)), "duplicates of each other share one number",
                  len(both), len(set(groups)))  # fmt: skip
        color = review_page.colors(groups)
        self.need(all(color[a] != color[b] for a, b in pairwise(groups) if a != b), "neighboring groups differ in color")
        self.need(groups == sorted(groups), "a group's merges are shown together")
        self.count["groups of duplicates, each in one color"] += len(color)

    def excused(self, m: Mapping[str, Any]) -> bool:
        """Whether a yes that "no longer holds" really doesn't: staff edited one of them, or their companies are two."""
        two = [(m["object"], self.w.now(m["object"], m[side])) for side in ("keep_id", "merge_id")]
        at = {self.w.now("accounts", c) for o, i in two for f in ("AccountId", "associatedcompanyid")
              if (c := self.w.recs[o].get(i, {}).get(f))}  # fmt: skip
        return "no longer holds" not in m["detail"] or len(at) > 1 or self.old.who[two[1]] in self.edited

    def gone(self) -> set[Key]:
        self._gone: set[Key] = getattr(self, "_gone", set())
        self._seen: int = getattr(self, "_seen", 0)
        self._gone |= {(m["obj"], m["gone"]) for m in self.w.merged[self._seen:]}
        self._seen = len(self.w.merged)
        return self._gone

    # --- afterwards: every record there ever was ---

    def check(self) -> None:
        w, old = self.w, self.old
        saved: dict[Key, set[tuple[str, str]]] = defaultdict(set)  # every value each record had just before a merge
        for path in (self.folder / "work" / "runs").glob(f"*/{LAST_LOOK}"):
            for line in path.read_text(encoding="utf-8").splitlines():
                x = json.loads(line)
                for i, s in x["records"].items():
                    saved[x["object"], i] |= set(s["values"].items())
        bosses: dict[str, set[str]] = defaultdict(set)  # a person -> every boss a copy of them had, by the saved files
        for (obj, i), values in saved.items():
            bosses[w.now(obj, i)] |= {v for f, v in values if (obj, f) == ("contacts", "ReportsToId") and v}
        asked = Counter(w.asked)
        self.need(max(asked.values(), default=0) <= 1, "no merge is sent twice", asked.most_common(1))
        self.need(sum(map(len, w.recs.values())) == len(old.who) - len(w.merged), "only a merge takes a record away")
        groups: dict[Key, set[str]] = defaultdict(set)
        left: dict[tuple[str, str], set[str]] = defaultdict(set)
        size: Counter[tuple[str, str]] = Counter()
        said: dict[tuple[str, str], int] = Counter()
        joined: Counter[Key] = Counter()
        for (obj, i), who in old.who.items():
            now = (obj, w.now(obj, i))
            joined[now] += 1
            groups[now].add(who)
            left[obj, who].add(now[1])
            size[obj, who] += 1
            said[obj, who] += (obj, i) in old.wants_quiet
        no = {"hubspot": ("hs_email_optout", "do_not_contact"), "salesforce": ("HasOptedOutOfEmail", "DoNotCall")}[old.crm]
        for obj, i in old.who:
            now = w.now(obj, i)
            self.need(now in w.recs[obj], "every record is still there, or in the one it was merged into", obj, i)
            if (here := w.recs[obj].get(now)) is None:
                continue
            alone = joined[obj, now] == 1
            first = {f: v for f, v in self.want[obj, i].items() if v}
            if alone:
                points = {"AccountId", "ReportsToId", "ParentId", "associatedcompanyid"}
                bad = {f: (v, here.get(f)) for f, v in first.items()
                       if (w.now("contacts" if f == "ReportsToId" else "accounts", v) if f in points else v) != here.get(f)}  # fmt: skip
                self.need(not bad, "a record nobody merged is as it was", obj, i, bad)
            else:
                kept = {f for f, v in first.items() if here.get(f) == v}
                self.need((obj, i) in saved, "both records are saved before a merge", obj, i)
                points = {"AccountId", "ReportsToId", "ParentId", "associatedcompanyid", "IsUnreadByOwner"}
                lost = {f: v for f, v in first.items() if f not in kept | points and (f, v) not in saved[obj, i]}
                self.need(not lost, "each value is in the merged record or in the saved file", obj, i, lost)
                gone = {f: v for f, v in first.items() if f not in points and not here.get(f)}
                self.need(not gone, "a merged record has a value wherever one of its copies had one", obj, i, gone)
            if (obj, i) in old.wants_quiet:
                self.count["records that said leave me alone"] += 1
                for f in no:
                    v = self.want[obj, i].get(f, "")
                    if v not in ("", "false"):
                        self.need(here.get(f, "") not in ("", "false"), "leave me alone is never lost", obj, i, f, here)
            off = {(k, x) for k, x in self.now(obj, self.links[obj, i]) if x != now} - old.linked(obj, now)
            # Two copies of a person can each name another boss, and there is room for one. The saved file has both.
            off = {(k, x) for k, x in off if k != "people reporting to them" or not (
                   w.recs["contacts"][x].get("ReportsToId") and any(w.now("contacts", b) == now for b in bosses[x]))}  # fmt: skip
            self.need(not off, "everything linked to a record is still linked to it", obj, i, off)
        for key, some in groups.items():
            self.need(len(some) == 1, "two that are different are never one", key, some)
        for key, n in size.items():
            if n > 1:
                self.count[f"{key[0]} kept {min(n, 6)} times"] += 1
                self.count["groups where one copy said leave me alone"] += 0 < said[key] < n
                self.count["groups with a leave me alone"] += said[key] > 0
                if len(left[key]) > 1:
                    self.unfinished(key, left[key])

    def now(self, obj: str, links: Links) -> Links:
        back = {v: k for k, v in self.w.kinds.items()} | {
            "Contacts": "contacts", "people reporting to them": "contacts",
            "AccountContactRelations": "contacts" if obj == "accounts" else "accounts"}  # fmt: skip
        return {(k, self.w.now(back.get(k, "accounts" if k == "companies" else k), x)) for k, x in links}

    def unfinished(self, key: tuple[str, str], ids: set[str]) -> None:
        """A duplicate that is still there: the cleanup said why, or never saw it."""
        obj, _ = key
        why = [v for pair, v in self.why.items() if {self.w.now(o, i) for o, i in pair if o == obj} & ids]
        self.count[f"left: {obj}: {why[-1] if why else 'never listed'}"] += len(ids) - 1


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, nargs="+", default=[1])
    ap.add_argument("--leads", type=int, default=LEADS)
    ap.add_argument("--crm", choices=("hubspot", "salesforce"))
    args = ap.parse_args(argv)
    wrong: list[str] = []
    for seed in args.seeds:
        for name in [args.crm] if args.crm else ["hubspot", "salesforce"]:
            with tempfile.TemporaryDirectory(prefix="gtm-merges-") as folder:
                t = Cleanup(seed, args.leads, name, Path(folder))
                had = {o: len(x) for o, x in t.w.recs.items()}
                t.run()
            wrong += t.wrong
            print(f"seed {seed} {name}: {had}, {len(t.w.merged):,} merges, {len(t.wrong)} thing(s) wrong", flush=True)
            for k, s in t.times.items():
                print(f"  {s:7.1f} s  {k}")
            for k, n in sorted(t.count.items()):
                print(f"  {n:7,}  {k}")
    for x in wrong[:40]:
        print(f"  WRONG: {x}")
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(main())
