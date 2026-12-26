"""Stress the cleanup with seeded random accounts that fight back.

    PYTHONPATH=src python -m tests.crm_writeback.stress --runs 1000000 --workers 4 [--start 0] [--only crash]

One run is one made-up HubSpot account taken through one whole cleanup by the real code: a random list, random
answers, plan, the two typed confirmations, apply, and a check. While it goes, HubSpot fails, answers garbage, loses
data in a merge or dies half way, and people edit the same records. Then ten promises are checked against what the
account really went through, which the code under test never sees. Every run comes from its own seed, so a failure is
repeated with `--start SEED --runs 1`. All data is made up. `ATTACKS` names what is thrown at a run; `--only` aims
every run at one of them.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import shutil
import sqlite3
import tempfile
import time
from collections import Counter
from collections.abc import Mapping, Sequence, Set
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import TOKEN_HERE, CallFailed, Client, Monitor, Request, Response, TransientError
from gtm_stack.crm_writeback import cleanup, desk, hubspot, salesforce, worklist
from gtm_stack.crm_writeback.pace import Meter, Pace
from gtm_stack.data import warehouse
from tests.crm_writeback import manager

ENV = {"GTM_ACME_HS": "made-up"}
FIELDS = ("city", "country", "tier", "score", "note")
SETTINGS = {"fields": "accounts:city,country,tier,score;contacts:jobtitle", "max_merges": "100", "approver": "Ana Ruiz",
            "merge_records": "accounts"}
KINDS = (*hubspot.LINKS, "quotes", "invoices", "2-7")  # the last is a custom object
STAGES = ("", "lead", "customer", "evangelist")  # HubSpot keeps the furthest of two, whichever record it is on
SECRET = "tax_id"  # a sensitive field: HubSpot lists it only when asked for those
NEVER = set(hubspot.MORE_LINKS) - set(KINDS)  # kinds this account answers 400 for
OWN_RULE = ("lifecyclestage", "hs_additional_domains")
WORDS = ("Reno", "reno", " Reno ", "St. Louis", "St Louis", "=1+1", "-", "@x", "+Plus", "'quoted", "a,b", 'say "hi"',
         "two\nlines", "tab\there", "Zoë", "東京", "ß", "0", "00", "1.0", "1e3", "false", "null", "None", " ", "x" * 300,
         "\u202eevil", "a\u00a0b", "'=1", ";", "'")  # fmt: skip
NAMES = ("Alder Labs", "ALDER  LABS", "alder labs", "Birch", "=Cobalt", "-Dune", "Elm, Inc", 'Fir "B"', "Zoë", "O'Hara",
         "東京", "'Quote", "+1 Co", "two\nlines")  # fmt: skip
ATTACKS = ("calm", "faults", "crash", "edits", "loses", "slow", "tamper", "answers", "everything")


LATER = datetime.now(UTC) + timedelta(days=1)


class Died(BaseException):
    """The process was killed."""


class Account:
    """A HubSpot account that keeps its own history of what really happened."""

    crm, title, site, calc, score, job = "hubspot", "name", "domain", "hs_calc", "score", "jobtitle"
    listed: Sequence[str] = ("city", "country", "tier")
    editable: Sequence[str] = ("name", *FIELDS)
    settings = SETTINGS
    kinds: Sequence[str] = KINDS
    never: Set[str] = NEVER
    untold: Set[str] = frozenset()  # what is linked and never read: the approver must be told of each by name
    own_rule: Sequence[str] = OWN_RULE
    tied, locked = hubspot.SYNCED, ""
    numbers: Sequence[str] = ("", "9")
    refused = 0  # merges this CRM turned down by a rule no plan can see

    def spelled(self, name: str) -> str:
        return name

    def widen(self) -> bool:
        """An admin gives the connection sight of more than it had when the files were saved."""
        if self.closed:
            self.closed.pop(sorted(self.closed)[0])
            return True
        return False

    def by_hand(self, gone: str) -> None:
        """Someone merges a company we were not able to merge into quite another one."""
        if gone in self.co and (others := sorted(set(self.co) - {gone, *(k for k, g in self.asked if g == gone)})):
            self.co.pop(gone), self.links.pop(gone)
            self.moved[gone] = others[0]
            self.edits.append((others[0], "deleted", self.calls))

    def __init__(self, r: random.Random, attack: str) -> None:
        self.r, self.attack, self.armed = r, attack, False
        self.names = {"name": True, "domain": True, **dict.fromkeys((*FIELDS, *OWN_RULE), True), hubspot.SYNCED: True,
                      "hs_calc": False, SECRET: True}  # fmt: skip
        ids = [str(i) for i in r.sample(range(1, 400), r.randint(2, 9))]
        self.co = {i: self._company() for i in ids}
        self.people = {str(i): {"jobtitle": r.choice(("", *WORDS))} for i in range(1000, 1000 + r.randint(0, 3))}
        linked = iter(r.sample(range(5000, 9000), 400))
        self.links: dict[str, dict[str, set[str]]] = {i: {k: {str(next(linked)) for _ in range(r.choice((0, 1, 1, 4)))}
                                                          for k in r.sample(self.kinds, r.randint(0, 4))} for i in ids}  # fmt: skip
        for i in ids:  # the companies kind holds other companies
            self.links[i].pop("companies", None)
        self.family: set[tuple[str, str]] = set()
        self.follows = r.random() < 0.7  # whether the other company's link follows a merge to the new id
        for _ in range(r.choice((0, 0, 0, 1, 2))):
            a, b = r.sample(ids, 2)
            self.family.add((a, b))
            for x, y in ((a, b), (b, a)):
                self.links[x].setdefault("companies", set()).add(y)
        self.labels = {(i, x): "Primary" for i in ids for x in self.links[i].get("contacts", ()) if r.random() < 0.5}
        self.closed = {k: r.choice((403, 404)) for k in ("quotes", "invoices", "schemas") if r.random() < 0.2}
        self.late: tuple[str, str] | None = None  # a merge HubSpot is still working on
        self.moved: dict[str, str] = {}
        self.new_ids, self.page = r.random() < 0.6, r.choice((1, 2, 100))
        self.merged: list[dict[str, Any]] = []  # each merge that landed, with both records just before it
        self.asked: list[tuple[str, str]] = []  # each merge sent
        self.updated: list[tuple[str, str, str, Any, Any, bool]] = []  # each field write that landed; the last says
        # whether a person changed that field after the code's last look at it
        self.edits: list[tuple[str, str, int]] = []  # what people changed: (company, field or link, at which call)
        self.last_read = 0  # the call that last read whole records
        self.hidden: dict[str, int] = {}  # a merged record not shown whole yet: reads left
        self.lossy: set[str] = set()
        self.calls = self.writes_seen = 0
        self.stop_at: int | None = None  # how many merges had been sent when one went wrong in a way that ends a run
        self.patient = r.random() < 0.5  # whether the run waits for the CRM, and asks what became of a lost answer
        self.unsure = ""  # a record whose merge got no answer, until someone reads what became of it
        self.rash = False  # whether another merge was sent before that

    def _company(self) -> dict[str, str]:
        r = self.r
        rec = {f: r.choice(("", "", *WORDS)) for f in FIELDS}
        rec |= {"name": r.choice(("", *NAMES)), "domain": r.choice(("", "a.example", "b.example")), "hs_calc": "1"}
        rec |= {"score": r.choice(("", "5", "5.0", "7")), "lifecyclestage": r.choice(STAGES)}
        rec[SECRET] = r.choice(("", "", "12-3", "45-6"))
        rec["hs_additional_domains"] = r.choice(("", "", "old.example"))
        return rec | {hubspot.SYNCED: "001X" if r.random() < 0.08 else ""}

    def saved_links(self, i: str) -> dict[str, set[str]]:
        """What a before file can hold of a company's links: every kind the key can read, and the labels."""
        out = {k: set(v) for k, v in self.links[i].items()
               if v and k not in self.closed and not (k == "2-7" and "schemas" in self.closed)}  # fmt: skip
        if primary := {x for x in out.get("contacts", ()) if (i, x) in self.labels}:
            out["contacts labelled Primary"] = primary
        return out

    def now(self, i: str) -> str:
        while i in self.moved:
            i = self.moved[i]
        return i

    def unseen(self) -> set[tuple[str, str]]:
        """What people changed after the code last looked: no program can see it before it writes."""
        return {(i, what) for i, what, at in self.edits if at > self.last_read}

    def edit(self) -> None:
        """Someone at the business changes, links, or deletes something."""
        r = self.r
        i = r.choice(sorted(self.co)) if self.co else ""
        what = r.random()
        if not i:
            return
        if what < 0.6:
            f = r.choice(self.editable)
            self.co[i][f] = r.choice(("", "edited", "edited 2")) if f != self.score else r.choice(self.numbers)
            self.edits.append((i, f, self.calls))
        elif what < 0.9:
            k = r.choice([k for k in self.kinds if k != "companies"])
            ids = self.links[i].setdefault(k, set())
            if ids and r.random() < 0.5:
                ids.remove(sorted(ids)[0])
            else:
                ids.add(str(r.randint(9000, 9999)))
            self.edits.append((i, k, self.calls))
        else:
            self.co.pop(i), self.links.pop(i)
            self.edits.append((i, "deleted", self.calls))

    def send(self, request: Request, timeout: float) -> Response:
        r, a = self.r, self.attack
        self.calls += 1
        path, body = urlsplit(request.url).path, self.body(request)
        write = self.is_merge(path) or path.endswith("/update")
        self.writes_seen += write
        if self.unsure and not write and self.unsure in request.url:
            self.unsure = ""
        if self.is_merge(path):
            self.rash |= bool(self.unsure)
            self.asked.append((body["primaryObjectId"], body["objectIdToMerge"]))
        if self.armed:
            if a in ("edits", "everything") and r.random() < 0.06:
                self.edit()
            if a in ("crash", "everything") and r.random() < (0.03 if a == "crash" else 0.004):
                if r.random() < 0.5:
                    self._answer(path, body, urlsplit(request.url).query)  # it landed, and nobody heard
                raise Died
            if a in ("faults", "everything") and r.random() < (0.05 if a == "faults" else 0.01):
                return self._fault(path, body, write)
        return self._answer(path, body, urlsplit(request.url).query)

    def wait(self, seconds: float) -> None:
        if self.late is not None and seconds >= wb.SETTLE_MINUTES * 60:  # by then the CRM has finished it
            self._merge(*self.late)
            self.late = None

    def is_merge(self, path: str) -> bool:
        return path.endswith("/merge")

    def body(self, request: Request) -> Any:
        return json.loads(request.body or b"{}")

    def _fault(self, path: str, body: Any, write: bool) -> Response:
        r = self.r
        kind = r.choice(("503", "503-landed", "429", "400", "text", "list", "empty", "403", "silent", "late"))
        if kind == "late" and self.is_merge(path):
            self.late = self.asked[-1]
        if write and kind in ("503-landed", "text", "list", "empty", "silent"):
            self._answer(path, body)
        if self.is_merge(path):
            if kind == "429":
                self.asked.pop()  # turned away unseen, so it may be sent again
            if kind not in ("400", "403"):  # refused in plain words: that pair stays two, and the next can go
                if not self.patient:
                    self.stop_at = len(self.asked)
                elif kind != "429":
                    self.unsure = body["objectIdToMerge"]
        if kind in ("silent", "late"):
            raise TransientError("network: reset")
        code = {"503": 503, "503-landed": 503, "429": 429, "400": 400, "403": 403}.get(kind, 200)
        text = {"text": b"<html>", "list": b"[]", "empty": b"{}"}.get(kind, b'{"category": "SOME_ERROR"}')
        return Response(code, {}, text)

    def _to(self, i: str, ids: Sequence[str]) -> list[dict[str, Any]]:
        return [{"toObjectId": x, "associationTypes": [{"label": self.labels.get((i, x))}]} for x in ids]

    def _answer(self, path: str, body: Any, query: str = "") -> Response:
        parts = path.strip("/").split("/")
        if path == "/crm/v3/schemas":
            return _json({"results": [{"objectTypeId": "2-7"}]}) if "schemas" not in self.closed else Response(
                403, {}, b"{}")  # fmt: skip
        if path == "/account-info/v3/details":
            return _json({"portalId": 1})
        if parts[:3] == ["crm", "v3", "properties"]:
            text, number = {"type": "string", "fieldType": "text"}, {"type": "number", "fieldType": "number"}
            one = {n: {"name": n, **(number if n == "score" else text), "calculated": not ok}
                   for n, ok in {**self.names, "jobtitle": True}.items()}  # fmt: skip
            if len(parts) > 4 and parts[4] not in one:
                return Response(404, {}, b"{}")
            return _json(one[parts[4]] if len(parts) > 4 else {"results": [
                one[n] for n in self.names if (n == SECRET) == (query == "dataSensitivity=sensitive")
                and "highly" not in query]})  # fmt: skip
        if parts[:3] == ["crm", "v4", "objects"]:
            if parts[4] not in self.co:
                return Response(404, {}, b"{}")
            if parts[6] in self.closed or parts[6] not in KINDS:
                return Response(self.closed.get(parts[6], 400), {}, b"{}")
            return _json({"results": self._to(parts[4], sorted(self.links.get(parts[4], {}).get(parts[6], ())))})
        if parts[1] == "v4":
            return self._links(parts[4], body)
        if parts[-1] == "merge":
            return self._merge(body["primaryObjectId"], body["objectIdToMerge"])
        if len(parts) == 4:  # the connection test's one company
            return _json({"results": [{"id": min(self.co)}]})
        table = self.co if parts[3] == "companies" else self.people
        if len(parts) == 5:
            rid = self.now(parts[4])
            return _json({"id": rid}) if rid in self.co else Response(404, {}, b"{}")
        if parts[-1] == "read":
            self.last_read = self.calls
            rows = [{"id": i["id"], "properties": {p: table[i["id"]].get(p) for p in body["properties"]}}
                    for i in body["inputs"] if i["id"] in table]  # fmt: skip
            return _json({"results": rows})
        ok = []
        for i in body["inputs"]:
            if i["id"] in table:
                for f, v in i["properties"].items():
                    self.updated.append((parts[3], i["id"], f, table[i["id"]].get(f), v,
                                         (i["id"], f) in self.unseen()))
                    table[i["id"]][f] = v
                ok.append({"id": i["id"]})
        return _json({"results": ok})

    def _links(self, kind: str, body: Any) -> Response:
        rows, errors = [], []
        for i in body["inputs"]:
            ids = sorted(self.links.get(i["id"], {}).get(kind, ()))
            if self.hidden.get(i["id"], 0) > 0:
                self.hidden[i["id"]] -= 1
                ids = ids[:-1]
            start = int(i.get("after", "0"))
            if self.armed and self.attack in ("faults", "everything") and self.r.random() < 0.02:
                errors.append({"subCategory": "crm.associations.TEMPORARILY_UNAVAILABLE"})  # a 207: some unread
                continue
            if not ids:
                errors.append({"subCategory": "crm.associations.NO_ASSOCIATIONS_FOUND"})
                continue
            row: dict[str, Any] = {"from": {"id": i["id"]},
                                   "to": self._to(i["id"], ids[start:start + self.page])}  # fmt: skip
            if start + self.page < len(ids):
                row["paging"] = {"next": {"after": str(start + self.page)}}
            rows.append(row)
        return _json({"results": rows, "errors": errors})

    def _trouble(self, keep: str, gone: str, new: str, a: Mapping[str, str], b: Mapping[str, str]) -> None:
        lost = False
        if self.attack in ("loses", "everything") and self.r.random() < (0.3 if self.attack == "loses" else 0.03):
            # Only what one of the two stuck and the key can read: a loss anywhere else can't be seen, and the approver
            # is told by name which links those are.
            full = [n for n, v in self.co[new].items() if v and (a.get(n) or b.get(n)) and self.names[n]
                    and n != "Flag__c"]  # fmt: skip
            some = [k for k in self.saved_links(new) if cleanup.LABELLED not in k and k in self.links[new]]
            if some and self.r.random() < 0.5:
                k = self.r.choice(sorted(some))
                was = {self.now(x) for x in self.links[new][k]}
                self.links[new][k].pop()  # two links to one company, by its old id and its new one, are one link
                lost = was != {self.now(x) for x in self.links[new][k]} and not self.unseen() & {(keep, k), (gone, k)}
            elif full:
                self.co[new][self.r.choice(sorted(full))] = ""
                lost = True
        if lost:
            self.lossy.add(new)
            self.stop_at = len(self.asked)
        if self.attack in ("slow", "everything"):
            self.hidden[new] = self.r.choice((0, 0, 3, 9, 40, 200))

    def _merge(self, keep: str, gone: str) -> Response:
        if keep == gone or keep not in self.co or gone not in self.co:
            return Response(400, {}, b'{"category": "VALIDATION_ERROR"}')
        related = any({self.now(x), self.now(y)} == {keep, gone} for x, y in self.family)
        saved = self.saved_links(keep), self.saved_links(gone)
        a, b, la, lb = self.co.pop(keep), self.co.pop(gone), self.links.pop(keep), self.links.pop(gone)
        new = str(100_000 + len(self.merged)) if self.new_ids else keep
        self.co[new] = {n: a.get(n) or b.get(n) or "" for n in {*a, *b}}
        self.co[new]["hs_calc"] = str(int(a["hs_calc"]) + int(b["hs_calc"]))
        self.co[new]["lifecyclestage"] = max(a["lifecyclestage"], b["lifecyclestage"], key=STAGES.index)
        more = {*a["hs_additional_domains"].split(";"), *b["hs_additional_domains"].split(";"), b["domain"]}
        self.co[new]["hs_additional_domains"] = ";".join(sorted(more - {"", self.co[new]["domain"]}))
        self.labels |= {(new, x): v for (i, x), v in self.labels.items() if i == keep}  # the other's marks are dropped
        self.links[new] = {k: la.get(k, set()) | lb.get(k, set()) for k in {*la, *lb}}
        self.moved |= {i: new for i in (keep, gone) if i != new}
        for links in self.links.values() if self.follows else ():
            if links.get("companies", set()) & {keep, gone}:
                links["companies"] = {new if i in (keep, gone) else i for i in links["companies"]}
        self._trouble(keep, gone, new, a, b)
        self.merged.append({"keep": keep, "gone": gone, "result": new, "values": {keep: a, gone: b},
                            "links": {keep: saved[0], gone: saved[1]}, "unseen": self.unseen(), "at": self.calls,
                            "related": related})  # fmt: skip
        return _json({"id": new})


SF_SETTINGS = {"fields": "accounts:BillingCity,billingcountry,Tier__c,Score__c;contacts:Title", "max_merges": "100",
               "approver": "Ana Ruiz", "instance_url": "https://acme.my.salesforce.com", "merge_records": "accounts"}  # fmt: skip


class Org(Account):
    """A Salesforce org. It merges only over SOAP, fills no empty field by itself, keeps the kept account's id, moves
    children by their one parent field, and refuses a merge that breaks one of its rules."""

    crm, title, site, calc, score, job = "salesforce", "Name", "Website", "Rollup__c", "Score__c", "Title"
    listed = ("BillingCity", "billingcountry", "Tier__c")  # one typed without its capitals: Salesforce takes any
    editable = ("Name", "BillingCity", "BillingCountry", "Tier__c", "Score__c", "Description", "Since__c")
    settings = SF_SETTINGS
    kinds = ("companies", "Contacts", "Opportunities", "Cases", "Tasks", "Notes", "Quotes__r", "Orders",
             "PendingOrderSummaries", salesforce.SHARED)  # fmt: skip
    never = untold = frozenset({"Odd.Acc__c", "TopicAssignments"})
    own_rule = ()
    address = ("BillingCity", "BillingCountry")
    tied, locked = "Outside_Id__c", "Locked__c"  # the second is one this user may see and not edit
    numbers = ("", "9.0")

    def __init__(self, r: random.Random, attack: str) -> None:
        super().__init__(r, attack)

        def sfid(i: str, kind: str = "001") -> str:
            return kind + i.rjust(15, "0")

        self.co = {sfid(i): c for i, c in self.co.items()}
        self.people = {sfid(i, "003"): {"Title": p["jobtitle"]} for i, p in self.people.items()}
        self.links = {sfid(i): {k: {sfid(x, "0AA") for x in ids} for k, ids in by.items() if k != "companies"}
                      for i, by in self.links.items()}  # fmt: skip
        self.who = {x: sfid(str(r.randint(1, 40)), "003") for by in self.links.values()
                    for x in by.get(salesforce.SHARED, ())}  # fmt: skip
        for a, b in sorted(self.family):
            if not self._above(sfid(a), sfid(b)):
                self.co[sfid(b)]["ParentId"] = sfid(a)
        self.family = {(c["ParentId"], i) for i, c in self.co.items() if c["ParentId"]}
        self.labels, self.new_ids = {}, False
        self.closed = {k: 400 for k in ("Quotes__r", "Orders") if r.random() < 0.2}
        # Lists answered for one account and refused for two: the first was seen on a live org.
        self.alone = {"PendingOrderSummaries", *(k for k in ("Tasks", "Cases", "ChildAccounts") if r.random() < 0.1)}
        self.names = {self.locked: False, "Number__c": False, self.calc: False, **dict.fromkeys(
            (*self.editable, "Website", "Flag__c", "ParentId", "CurrencyIsoCode", self.tied), True)}  # fmt: skip
        for n, c in enumerate(self.co.values()):
            c["Number__c"] = f"CUST-{n}"
        self.old = {x for by in self.links.values() for x in by.get("Tasks", ()) if r.random() < 0.3}  # archived
        self.cursors: dict[str, tuple[str, str, int]] = {}
        self.rest: dict[str, list[dict[str, Any]]] = {}  # accounts still to come on a next page
        self.late_fill: Mapping[str, str] = {}

    def _company(self) -> dict[str, str]:
        r = self.r
        words = ("", "", *WORDS, "cr\r\nlf", TOKEN_HERE, "</o:Tier__c>", "a&amp;b<c>")
        rec = {f: r.choice(words) for f in ("BillingCity", "BillingCountry", "Tier__c", "Description")}
        return rec | {
            "CurrencyIsoCode": r.choice(("USD", "USD", "USD", "JPY")),
            "Name": r.choice([n for n in NAMES if n]), "Website": r.choice(("", "a.example", "b.example")),
            "Rollup__c": "1.0", "Score__c": r.choice(("", "5.0", "7.0", "1e+16")), "ParentId": "",
            "Since__c": r.choice(("", "2026-01-02T03:04:05.000+0000", "2025-01-02T03:04:05.000+0000")),
            "Locked__c": r.choice(("", "", "", "", "", "kept safe")),
            "Flag__c": r.choice(("true", "false")), "Outside_Id__c": "X1" if r.random() < 0.08 else ""}  # fmt: skip

    def spelled(self, name: str) -> str:
        return next((n for n in self.names if n.casefold() == name.casefold()), name)

    def _above(self, i: str, top: str) -> bool:
        """Whether `i` is `top` or somewhere under it."""
        while i and i != top:
            i = self.co[i]["ParentId"] if i in self.co else ""
        return i == top

    def widen(self) -> bool:
        if self.r.random() < 0.5:
            self.names[self.locked] = True
            return True
        return super().widen()

    def edit(self) -> None:
        if self.co and self.r.random() < 0.15:  # by a robot that may: our own user may only look
            i = self.r.choice(sorted(self.co))
            self.co[i][self.locked] = self.r.choice(("", "held", "held 2"))
            self.edits.append((i, self.locked, self.calls))
            return
        was = {j: c["ParentId"] for j, c in self.co.items()}
        super().edit()
        i, what, _ = self.edits[-1] if self.edits else ("", "", 0)
        if what == "Name" and i in self.co and not self.co[i]["Name"]:
            self.co[i]["Name"] = "Renamed"  # Salesforce lets no account go without a name
        if what == "Since__c" and i in self.co and self.co[i][what]:
            self.co[i][what] = "2024-01-02T03:04:05.000+0000"
        for x in self.links.get(i, {}).get(what, set()).copy() if what in self.kinds else ():
            if not x.startswith("0AA"):
                self.links[i][what].remove(x)
                self.links[i][what].add(new := "0AA" + x.rjust(15, "0"))
                self.who[new] = "003" + "Z" * 15
        for gone in set(was) - set(self.co):  # its children are left with no parent, and its parent with one less
            self.edits.append((was[gone], "companies", self.calls))
            for j, c in self.co.items():
                if c["ParentId"] == gone:
                    c["ParentId"] = ""
                    self.edits += [(j, "ParentId", self.calls), (j, "companies", self.calls)]

    def saved_links(self, i: str) -> dict[str, set[str]]:
        out = {k: set(v) for k, v in self.links[i].items() if v and k not in self.closed}
        if up := self.co[i]["ParentId"]:
            out[salesforce.PARENT] = {up}
        if near := {j for j, c in self.co.items() if c["ParentId"] == i} | ({up} if up else set()):
            out["companies"] = near
        if people := {self.who[x] for x in out.get(salesforce.SHARED, ())}:
            out[salesforce.AT] = people
        return out

    def is_merge(self, path: str) -> bool:
        return "/Soap/" in path

    def body(self, request: Request) -> Any:
        if not self.is_merge(urlsplit(request.url).path):
            return super().body(request)
        o, p = "{urn:sobject.partner.soap.sforce.com}", "{urn:partner.soap.sforce.com}"
        top = ElementTree.fromstring((request.body or b"").decode())
        need(top.findtext(f".//{p}sessionId") == ENV["GTM_ACME_HS"], "the call is signed")
        need((request.body or b"").count(ENV["GTM_ACME_HS"].encode()) == 1, "the token goes nowhere else")
        master = top.find(f".//{p}masterRecord")
        assert master is not None
        cells = {x.tag.removeprefix(o): x.text or "" for x in master}
        need(cells.pop("type") == "Account", "only accounts are merged")
        for f in ("Since__c",):
            if f in cells:
                need(cells[f].endswith("+00:00"), "a time is sent the way XML writes one", cells[f])
                cells[f] = cells[f][:-3] + "00"
        gone = [x.text for x in top.iter(f"{p}recordToMergeIds")]
        need(len(gone) == 1, "one merge a call")
        return {"primaryObjectId": cells.pop("Id"), "objectIdToMerge": gone[0], "fill": cells}

    def send(self, request: Request, timeout: float) -> Response:
        if "Idempotency-Key" in request.headers:  # as a live org does
            return Response(400, {}, b'[{"errorCode": "IDEMPOTENCY_NOT_SUPPORTED"}]')
        if request.method == "PATCH":  # the shape the base class looks for
            request = Request("POST", request.url + "/update", request.headers, request.body)
        return super().send(request, timeout)

    def _answer(self, path: str, body: Any, query: str = "") -> Response:
        if self.is_merge(path):
            return self._soap(body["primaryObjectId"], body["objectIdToMerge"], body["fill"])
        if path.endswith("/describe"):
            kinds = [("Account", "ChildAccounts"), ("AccountHistory", "Histories"), ("Odd", None),
                     ("TopicAssignment", "TopicAssignments"),
                     *(("Any", k) for k in self.kinds if k != "companies")]  # fmt: skip
            types = {"Score__c": "currency", "Rollup__c": "double", "Flag__c": "boolean", "Since__c": "datetime"}
            both = {"Title": True, **self.names}
            return _json({"fields": [{"name": "Id", "type": "id"}, {"name": "BillingAddress", "type": "address"}] + [
                {"name": n, "type": types.get(n, "string"), "updateable": ok, "externalId": n == self.tied,
                 "calculated": n == self.calc, "autoNumber": n == "Number__c"}
                for n, ok in both.items() if (n == "Title") == ("/Contact/" in path)],
                "childRelationships": [{"childSObject": o, "field": "Acc__c", "relationshipName": k} for o, k in kinds]})  # fmt: skip
        if path.endswith("/update"):
            return self._update(body["records"])
        if "/query/" in path or "/queryAll/" in path:
            cursor = path.rsplit("/", 1)[-1]
            return self._accounts(self.rest[cursor], path) if cursor in self.rest else _json(
                self._page(*self.cursors[cursor]))  # fmt: skip
        q = parse_qs(query)["q"][0]
        if "LIMIT 1" in q:
            return _json({"done": True, "records": [{"Id": min(self.co)}]})
        ids = re.findall(r"'(\w{18})'", q)
        if path.endswith("/queryAll") and "(SELECT" not in q:
            now = self.now(ids[0])
            if now in self.co:
                into = self.moved.get(ids[0])
                return _json({"done": True, "records": [
                    {"Id": ids[0], "IsDeleted": into is not None, "MasterRecordId": into}]})  # fmt: skip
            return _json({"done": True, "records": []})
        if "(SELECT" in q:
            kinds_asked = re.findall(r" FROM (\w+)(?: WHERE IsDeleted = false)?\)", q)
            every = path.endswith("/queryAll")
            need(not every or q.count("IsDeleted = false") == len(kinds_asked), "a deleted record is no link", q)
            if set(kinds_asked) & set(self.closed):
                return Response(400, {}, b'[{"errorCode": "INVALID_FIELD"}]')
            if len(ids) > 1 and set(kinds_asked) & self.alone:
                return Response(400, {}, b'[{"errorCode": "UNSUPPORTED_QUERY"}]')
            rows = []
            for i in (i for i in ids if i in self.co):
                short = self.hidden.get(i, 0) > 0
                self.hidden[i] = self.hidden.get(i, 0) - 1
                rows.append({"Id": i} | {k: self._first(i, k, short, every) for k in kinds_asked})
            return self._accounts(rows, path)
        self.last_read = self.calls
        table = self.people if " FROM Contact " in q else self.co
        names = q.split("SELECT Id, ")[1].split(" FROM ")[0].split(", ")
        return _json({"done": True, "records": [
            {"Id": i, **{self.spelled(n): self._typed(n, table[i][self.spelled(n)]) for n in names}}
            for i in ids if i in table]})  # fmt: skip

    def _typed(self, name: str, v: str) -> Any:
        if name in ("Score__c", "Rollup__c"):
            return float(v) if v else None
        return v == "true" if name == "Flag__c" else v or None

    def _accounts(self, rows: list[dict[str, Any]], path: str) -> Response:
        """What is inside a record counts toward a page too, so even a few accounts can come on several."""
        some, rest = rows[:self.page], rows[self.page:]
        out: dict[str, Any] = {"done": not rest, "records": some}
        if rest:
            self.rest[cursor := f"01gA{len(self.rest)}"] = rest
            out["nextRecordsUrl"] = f"{salesforce.DATA}/{'queryAll' if 'queryAll' in path else 'query'}/{cursor}"
        return _json(out)

    def _first(self, i: str, kind: str, short: bool, every: bool) -> Any:
        ids = {j for j, c in self.co.items() if c["ParentId"] == i} if kind == "ChildAccounts" else self.links[i].get(kind)
        ids = (ids or set()) - (set() if every else self.old)  # a plain query says nothing of the archived ones
        if not ids:
            return None
        cursor = f"01g{len(self.cursors)}"
        self.cursors[cursor] = (" ".join(sorted(ids)[:-1] if short else sorted(ids)), cursor, 0)
        return self._page(*self.cursors[cursor])

    def _page(self, ids: str, cursor: str, start: int) -> dict[str, Any]:
        some, end = ids.split(), start + self.page
        out = {"done": end >= len(some), "records": [{"Id": x, "ContactId": self.who.get(x)} for x in some[start:end]]}
        if end < len(some):
            self.cursors[f"{cursor}-{end}"] = (ids, cursor, end)
            out["nextRecordsUrl"] = f"{salesforce.DATA}/query/{cursor}-{end}"
        return out

    def _update(self, records: Sequence[dict[str, Any]]) -> Response:
        out = []
        for rec in records:
            i, obj = rec.pop("id"), rec.pop("attributes")["type"]
            table = self.co if obj == "Account" else self.people
            if i in table:
                for name, v in rec.items():
                    f = self.spelled(name)
                    self.updated.append(("companies" if obj == "Account" else "contacts", i, f, table[i].get(f), v,
                                         (i, f) in self.unseen()))  # fmt: skip
                    table[i][f] = v
            out.append({"success": i in table, "errors": [] if i in table else [{"statusCode": "ENTITY_IS_DELETED"}]})
        return _json(out)

    def _merge(self, keep: str, gone: str) -> Response:  # one still on its way: it was asked for with its values
        return self._soap(keep, gone, self.late_fill)

    def _fault(self, path: str, body: Any, write: bool) -> Response:
        out = super()._fault(path, body, write) if not self.is_merge(path) else None
        if out is None:
            self.late_fill = body["fill"]
            out = super()._fault(path, body, write)
        return out

    def _soap(self, keep: str, gone: str, fill: Mapping[str, str]) -> Response:
        why = ""
        if keep == gone or keep not in self.co or gone not in self.co:
            why = "ENTITY_IS_DELETED"
        elif self.saved_links(keep).get(salesforce.AT, set()) & self.saved_links(gone).get(salesforce.AT, set()):
            why = "DUPLICATE_VALUE"
        else:
            up = {i: c["ParentId"] for i, c in self.co.items()} | ({keep: fill["ParentId"]} if "ParentId" in fill else {})
            up = {i: keep if p == gone else p for i, p in up.items() if i != gone}
            at = keep
            for _ in up:
                at = up.get(at, "")
            why = "CIRCULAR_DEPENDENCY" if at else ""
        if why:
            self.refused += 1
            return _xml(f"<success>false</success><errors><message>no &lt;success></message><statusCode>{why}</statusCode>"
                        "</errors><id xsi:nil=\"true\"/>")  # fmt: skip
        saved = self.saved_links(keep), self.saved_links(gone)
        a, b, lb = dict(self.co[keep]), self.co.pop(gone), self.links.pop(gone)
        late = {f for i, f in self.unseen() if i in (keep, gone)}
        need("Score__c" not in fill or a["CurrencyIsoCode"] == b["CurrencyIsoCode"], "no amount changes currency", a, b)
        need(not set(self.address) & set(fill) or set(self.address) & late or not any(
            a[f] and not cleanup._same(a[f], b[f]) for f in self.address), "no address is half of each company's", a, b)
        need(not b[self.locked] or b[self.locked] == a[self.locked] or self.locked in late,
             "a value we can't carry over never goes", a, b)  # fmt: skip
        related = {self.now(x) for pair in self.family for x in pair if {self.now(y) for y in pair} == {keep, gone}}
        self.co[keep] |= {**fill, self.calc: str(float(a[self.calc]) + float(b[self.calc]))}
        for i, p in up.items():
            self.co[i]["ParentId"] = p
        self.links[keep] = {k: self.links[keep].get(k, set()) | lb.get(k, set()) for k in {*self.links[keep], *lb}}
        self.moved[gone] = keep
        self._trouble(keep, gone, keep, a, b)
        self.merged.append({"keep": keep, "gone": gone, "result": keep, "values": {keep: a, gone: b},
                            "links": {keep: saved[0], gone: saved[1]}, "unseen": self.unseen(), "at": self.calls,
                            "related": bool(related)})  # fmt: skip
        return _xml(f"<id>{keep}</id><mergedRecordIds>{gone}</mergedRecordIds><success>true</success>")


def _xml(result: str) -> Response:
    return Response(200, {}, ('<?xml version="1.0"?><soapenv:Envelope><soapenv:Body><mergeResponse><result>' + result
                              + "</result></mergeResponse></soapenv:Body></soapenv:Envelope>").encode())  # fmt: skip


CRMS: dict[str, type[Account]] = {"hubspot": Account, "salesforce": Org}


def _json(body: Any) -> Response:
    return Response(200, {}, json.dumps(body).encode())


class Broken(AssertionError):
    pass


def need(ok: object, promise: str, *seen: object) -> None:
    if not ok:
        raise Broken(f"{promise}: {seen!r}"[:600])


_CONN: sqlite3.Connection | None = None


def database() -> sqlite3.Connection:
    """One in-memory database per worker, emptied between runs (making its tables is the slow part)."""
    global _CONN
    if _CONN is None:
        conn = warehouse.connect(":memory:")
        warehouse.migrate(conn)
        for kind in CRMS.values():
            ig.connect(conn, "acme", f"{kind.crm}-write", {"token": "env:GTM_ACME_HS"}, settings=dict(kind.settings))
            ok, why = ig.test(conn, "acme", f"{kind.crm}-write", transport=kind(random.Random(0), "calm"),
                              audit=guard.ListAudit(), monitor=Monitor(), env=ENV)  # fmt: skip
            assert ok, why
            ig.enable(conn, "acme", f"{kind.crm}-write")
        conn.commit()
        _CONN = conn
    _CONN.rollback()
    _CONN.execute("DELETE FROM reviews")
    _CONN.execute("DELETE FROM crm_merges")
    _CONN.execute("DELETE FROM crm_cleanups")
    _CONN.execute("DELETE FROM crm_writes")
    _CONN.execute("DELETE FROM crm_write_runs")
    _CONN.commit()
    return _CONN


def lists(r: random.Random, a: Account, folder: Path) -> set[tuple[str, str]] | None:
    """The two lists, as the last sync would make them, answered by someone in a hurry. Returns the pairs that got a
    yes, or None when a spreadsheet spoiled the list afterwards."""
    ids = sorted(a.co)
    r.shuffle(ids)
    messy = a.attack in ("answers", "everything")
    pairs: set[frozenset[str]] = set()
    if messy and r.random() < 0.5:  # any pairs at all: chains, loops, one company twice
        pairs = {frozenset(r.sample(ids, 2)) for _ in range(r.randint(1, 5))}
    elif messy and len(ids) > 2 and r.random() < 0.4:  # three that look alike, answered pair by pair
        x, y, z = r.sample(ids, 3)
        pairs = {frozenset((x, y)), frozenset((x, z)), frozenset((y, z))}
    else:  # groups that merge into one record each
        while len(ids) > 1 and r.random() < 0.85:
            keep = ids.pop()
            pairs |= {frozenset((keep, ids.pop())) for _ in range(min(len(ids), r.choice((1, 1, 1, 2, 3))))}
    rows: list[tuple[object, ...]] = []
    weight = {i: n for n, i in enumerate(sorted(a.co, key=lambda i: (sum(i in p for p in pairs), i)))}
    for p in sorted(pairs, key=sorted):
        gone, keep = sorted(p, key=lambda i: weight[i])
        side = [(f"{a.crm}:{i}", a.co[i][a.title], a.co[i][a.site], 0, 0) for i in (keep, gone)]
        rows.append((r.choice(("yes", "YES", " y ", "yes", "no", "", "not sure")), "merge", *side[0], *side[1], "why"))
    listed = {f: wb.Field(f, "text", True) for f in a.listed}
    going = {str(row[7]).split(":")[1] for row in rows}
    names = {i: c[a.title] for i, c in a.co.items()}
    fixes = worklist.fix_rows("accounts", listed,
                              {i: {f: c[a.spelled(f)] for f in a.listed} for i, c in a.co.items()
                               if messy or i not in going}, names, a.crm)  # fmt: skip
    fixes += worklist.fix_rows("contacts", {a.job: wb.Field(a.job, "text", True)}, a.people, {}, a.crm)
    answered: list[tuple[object, ...]] = []
    for f in fixes:
        if r.random() < 0.3:
            f = ("yes", *f[1:6], r.choice(("Ely", "Napa", *WORDS)) if messy or not f[6] else f[6], *f[7:])
        answered.append(f)
    worklist.save(folder, worklist.companies(rows), answered)
    if messy and r.random() < 0.3:
        spoil(r, folder / r.choice((worklist.MERGES, worklist.FIXES)))
        return None
    return {(str(w[2]).split(":")[1], str(w[7]).split(":")[1]) for w in rows
            if str(w[0]).strip().lower() in ("yes", "y")}  # fmt: skip


def spoil(r: random.Random, path: Path) -> None:
    """What a spreadsheet does to a list: one column sorted or slid without the others, or odd words in it."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        head, *rows = list(csv.reader(f))
    col = r.randrange(len(head))
    cells = [row[col] for row in rows]
    how = r.random()
    cells = sorted(cells) if how < 0.4 else cells[1:] + cells[:1] if how < 0.8 else [r.choice(WORDS) for _ in cells]
    for row, cell in zip(rows, cells, strict=True):
        row[col] = cell
    with path.open("w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows([head, *rows])


@patch.object(desk, "TRY", 1)  # so that a small CRM gets a trial too
def run(seed: int, attack: str, home: Path, crm: str = "hubspot") -> str:
    """One whole cleanup. Returns how it ended; raises Broken when a promise did not hold."""
    r = random.Random(f"{attack}:{seed}")
    a, conn, audit = CRMS[crm](r, attack), database(), guard.ListAudit()
    folder = home / "work"
    shutil.rmtree(folder, ignore_errors=True)
    limit = r.choice((1, 2, 100))
    conn.execute("UPDATE integrations SET settings = ? WHERE provider = ?",
                 (json.dumps({**a.settings, "max_merges": str(limit)}), f"{crm}-write"))  # fmt: skip
    conn.commit()
    c = ig.get(conn, "acme", f"{crm}-write")

    def approved(ops: set[str], calls: int, **kw: Any) -> Client:
        return ig.client(c, transport=send, audit=audit, monitor=Monitor(), env=ENV, sleep=lambda s: None,
                         approve=guard.approver(ops, calls), **kw)  # fmt: skip

    send = Meter(a)
    pace = Pace(send if a.patient else None, sleep=a.wait)
    d = desk.Desk("acme", crm, home, folder, conn, c, approved(set(), 0), approved, pace, audit)
    listed = {i: dict(v) for i, v in a.co.items()}
    truly = lists(r, a, folder)
    names_ok = {frozenset((x[1].split(":")[1], x[3].split(":")[1])) for x in
                json.loads((folder / worklist.MADE).read_text())["merges"]}  # fmt: skip
    for _ in range(r.choice((0, 0, 0, 1, 3)) if attack in ("edits", "everything") else 0):
        a.edit()
    a.armed = attack in ("faults", "crash", "everything") and r.random() < 0.3
    # --- plan
    try:
        yes, _, changes = worklist.read(folder, crm)
        need(truly is None or {(p.keep, p.merge) for p in yes} == truly, "only a typed yes is a yes", yes, truly)
        need(all(frozenset((p.keep, p.merge)) in names_ok for p in yes), "only pairs from the list", yes)
        for ch in changes:
            need(ch.value and str(ch.value).strip(), "a correction never empties a field", ch)
        plan = d.plan()
    except (wb.WritebackError, CallFailed) as err:
        need(a.writes_seen == 0, "a refused plan sends nothing", err)
        return "plan refused"
    except Died:
        need(a.writes_seen == 0, "planning sends nothing")
        return "died planning"
    need(a.writes_seen == 0, "planning sends nothing")
    stuck = {p.merge for p, _ in plan.blocked}
    where = folder / "runs" / plan.run_id
    every, whole = cleanup.load(where)
    before = every.get("accounts", {})
    saved = whole["parts"].get("accounts", {"links_not_read": []})
    named = told_unread(saved)
    goes = {p.merge for p in plan.pairs}
    need(not plan.waiting or len(plan.pairs) == limit or goes, "a pair waits only for the limit, or for one before it")
    need(attack in ("faults", "everything") or named <= {"2-7" if k == "schemas" else k for k in a.closed} | a.never,
         "no kind of link is called unreadable when it isn't", named)  # fmt: skip
    need(not plan.pairs or {"2-7" if k == "schemas" else k for k in a.closed} <= named,
         "every kind of link the key can't read is named", a.closed, named)  # fmt: skip
    need(not plan.pairs or a.untold <= named, "every kind of link we don't read is named", named)
    planned = {(p.keep, p.merge) for p in plan.pairs}
    calm = attack != "everything"  # there, people may edit while the plan is being made
    for i, s in before.items() if calm else ():
        need(dict(s.values) == {n: v for n, v in a.co[i].items() if v} and
             {k: set(v) for k, v in s.links.items()} == {k: v for k, v in a.saved_links(i).items()
                                                                if k.split(cleanup.LABELLED)[0] not in named},
             "the before file holds the whole record", i, s)  # fmt: skip
    for keep, gone in planned:
        both = {keep, *(g for k, g in planned if k == keep)}
        need(not any(both & set(before[i].links.get("companies", ())) for i in both), "no family in one merged record")
        ca, cb = before[keep], before[gone]
        need(not cb.values.get(a.tied), "a record another system finds by its id is never merged away", gone)
        need(gone not in ca.links.get("companies", ()) and keep not in cb.links.get("companies", ()),
             "a parent and child are never merged", keep, gone)  # fmt: skip
        for i in (keep, gone):
            need(cleanup._same(listed[i][a.title], before[i].values.get(a.title, "")), "a renamed company is not merged", i)
    # --- between the plan and the yes
    a.armed = attack in ("edits", "everything")
    for _ in range(r.choice((0, 0, 1, 2)) if a.armed else 0):
        a.edit()
    skipped = manager.sometimes(r, d, plan) if attack in ("answers", "everything") else set()
    try:
        shown = manager.confirmed(d, plan.run_id)
    except wb.WritebackError:
        need(not plan.fixes and not {("accounts", g) for g in goes} - skipped, "a plan with something to do can be confirmed")
        return "nothing to do"
    name, phrase, digest = shown.approver, shown.phrase, shown.digest
    refused = False
    if attack in ("tamper", "everything") and r.random() < (0.8 if attack == "tamper" else 0.1):
        refused = True
        path = where / r.choice((cleanup.BEFORE, cleanup.BEFORE_CSV, cleanup.AFTER_CSV))
        how = r.randrange(6)
        if how == 0:
            path.unlink()
        elif how == 1:
            raw = bytearray(path.read_bytes())
            raw[r.randrange(len(raw))] ^= 1 << r.randrange(8)
            path.write_bytes(bytes(raw))
        elif how == 2:
            path.write_bytes(path.read_bytes()[:-1])
        elif how == 3:
            name = r.choice(("", "Ana", " Ana \n", "yes", "Ana " + "x" * 120))
        elif how == 4:
            n = len(plan.pairs)
            phrase = r.choice(("", "yes", phrase.lower(), f"MERGE {n + 1}", "MERGE", phrase + "0", "Y"))
        else:
            digest = r.choice(("", digest[:-1], digest.upper() + "x"))
    wider = attack in ("edits", "everything") and r.random() < 0.05 and a.widen()
    # --- apply
    a.armed = attack in ("faults", "crash", "edits", "everything")
    ended, done = "", None
    try:
        if not refused and shown.trial and r.random() < 0.5:
            phrase = shown.trial
        done = d.apply(plan.run_id, name=name, phrase=phrase, digest=digest, user="stress")
        ended = done.status
        need(phrase != shown.trial or len(a.asked) <= desk.TRY, "a trial merges no more than it says", a.asked)
    except wb.WritebackError as err:
        need(refused, "an honest yes is carried out", err)
        need(a.writes_seen == 0, "a refused yes sends nothing", err)
        return "yes refused"
    except Died:
        ended = "died"
    need(not refused, "a wrong yes or a changed file sends nothing", ended)
    need(not (wider and {("accounts", g) for g in goes} - skipped and a.writes_seen), "nothing is sent once more is seen than was saved")
    promises(a, plan, before, where, done)
    for m in cleanup.merges(conn, "acme", plan.run_id):
        landed = [x["at"] for x in a.merged if x["gone"] == m["merge_id"]]
        need(m["status"] != "merged" or a.last_read > landed[0], "a merge is only called done once it was read back", m)
    # --- afterwards, with the CRM well again
    a.armed, sent = False, a.writes_seen
    unsure = [g for _, g in a.asked if g in a.co]
    if unsure and a.late is None and attack in ("faults", "crash", "everything") and r.random() < 0.3:
        a.by_hand(unsure[-1])
    if ended == "died":
        conn.rollback()
    try:
        after = d.check(plan.run_id)
        if a.late is not None:  # HubSpot finishes it after all, once we have looked too early
            sure = [m["status"] for m in cleanup.merges(conn, "acme", plan.run_id) if m["merge_id"] == a.late[1]]
            need("failed" not in sure, "a merge still on its way is never called failed", sure)
            a._merge(*a.late)
        after = d.check(plan.run_id, now=LATER)
    except wb.WritebackError as err:
        need(ended == "died" and cleanup.run_status(conn, "acme", plan.run_id) == "planned" and not a.merged
             and not a.updated, "every applied run can be checked", err)  # fmt: skip
        return "died before it began"
    d.save_result(plan.run_id)
    need(a.writes_seen == sent, "a check sends nothing")
    truth(a, plan, conn, after, where)
    if not a.edits and not a.lossy:
        told_true(a, d.after(plan.run_id), conn, plan.run_id)
    while after.merges["planned"] and (attack == "calm" or r.random() < 0.7):  # after a trial, or when it was stopped
        a.armed = attack in ("faults", "crash", "edits", "everything")
        a.stop_at = None if not a.lossy else a.stop_at
        done, was = None, after.merges["planned"]
        try:
            shown = d.confirmation(plan.run_id)
            need(len(shown.merges) == was, "going on asks about what is left, all of it", shown.merges, after)
            done = d.apply(plan.run_id, name=shown.approver, phrase=r.choice((shown.phrase, shown.trial or shown.phrase)),
                           digest=shown.digest, user="stress")  # fmt: skip
            ended = f"{ended}, then {done.status}"
        except wb.WritebackError as err:
            need(attack != "calm" and re.search("needs a look|not every correction|answered no", str(err)),
                 "a cleanup that stopped can go on", err)  # fmt: skip
            break
        except Died:
            conn.rollback()
        promises(a, plan, before, where, done)
        a.armed = False
        a.unsure = ""
        after = d.check(plan.run_id, now=LATER)
        d.save_result(plan.run_id)
        truth(a, plan, conn, after, where)
    if attack == "calm":
        # The same list, planned again, gets to every yes. A blocked pair can come free when its two parents merge.
        for _ in range(plan.waiting + len(plan.blocked)):
            if not plan.waiting:
                break
            plan = d.plan()
            stuck |= {p.merge for p, _ in plan.blocked}
            need(not any("no longer" in why for _, why in plan.blocked), "nobody deletes in a calm run", plan.blocked)
            if not plan.pairs:
                break
            shown = manager.confirmed(d, plan.run_id)
            end = d.apply(plan.run_id, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="stress")
            need(a.refused or (end.status == "applied" and end.merges["merged"] + len(
                looped(conn, plan.run_id)) == len(plan.pairs)),
                 "a calm run merges all it planned", end)  # fmt: skip
        need(not plan.waiting, "every yes gets its turn", plan.waiting)
        need(not any(m["related"] for m in a.merged), "a parent and child are never merged, whatever their ids became")
        joined = {m["gone"] for m in a.merged}
        for keep, merge in truly or ():
            need(a.refused or merge in joined or merge in stuck or merge in looped(conn), "a yes is merged or named as blocked", keep, merge)
    need(not {("accounts", g) for _, g in a.asked} & skipped, "what the manager skipped is never sent", skipped)
    return ended


def looped(conn: sqlite3.Connection, run_id: str = "%") -> set[str]:
    """Pairs left alone, with that reason, because an earlier merge in the run put one company above the other."""
    return {str(m["merge_id"]) for m in conn.execute(
        "SELECT merge_id FROM crm_merges WHERE run_id LIKE ? AND status = 'skipped_changed' AND detail LIKE '%a loop'",
        (run_id,))}  # fmt: skip


def told_unread(saved: Mapping[str, Any]) -> set[str]:
    """The kinds of link the approver is told by name that the before file leaves out."""
    return {"2-7" if k == "custom objects" else k for k in saved["links_not_read"]}


def told_true(a: Account, rows: Sequence[dict[str, Any]], conn: sqlite3.Connection, run_id: str) -> None:
    """The after file the approver read is what the CRM holds, for every company whose merges all happened."""
    told = {(x["from_record_id"], a.spelled(str(x["field"]))) for x in rows if x["value_replaced"]}
    for m in a.merged:
        for f, v in m["values"][m["gone"]].items():
            kept = a.co[a.now(m["result"])][f]
            need(not v or a.now(v) == a.now(kept) or f in (a.calc, *a.own_rule) or (m["gone"], f) in told,
                 "every value a merge drops is named in the after file", m["gone"], f, v, kept)  # fmt: skip
    state: dict[str, set[str]] = {}
    for m in cleanup.merges(conn, "acme", run_id):
        if m["status"] not in ("declined", "blocked"):
            state.setdefault(m["keep_id"], set()).add(m["status"])
    for x in rows:
        i = str(x["record_id"])
        if x["record"] != "company" or state.get(i) != {"merged"}:
            continue
        rec, name = a.co[a.now(i)], a.spelled(str(x["field"]))
        if x["what"] == "linked":
            left = a.saved_links(a.now(i)).get(name, set())
            need(str(x["value_after"]) in left or a.now(str(x["value_after"])) in {a.now(j) for j in left},
                 "each link the after file shows is there", x)  # fmt: skip
        elif name in (a.calc, a.locked) and str(x["value_after"]).startswith(f"decided by the CRM ({cleanup.WORKED_OUT}"):
            need(rec[name], "a field Salesforce sets still has a value", x)
        elif name in a.own_rule and str(x["value_after"]).startswith("decided by the CRM"):
            need(rec[name], "a field with HubSpot's own rule still has a value", x)
        else:
            need(rec[name] in (x["value_after"], a.now(str(x["value_after"]))), "the CRM holds what the after file promised", x, rec[name])


def promises(a: Account, plan: cleanup.Plan, before: dict[str, cleanup.Snapshot], where: Path,
             done: cleanup.Outcome | None) -> None:  # fmt: skip
    """What must hold the moment the run ends, whatever went wrong in it."""
    yes = {(p.keep, p.merge) for p in plan.pairs}
    root: dict[str, str] = {}  # a merged record's id -> the kept id it began as
    for m in a.merged:
        root[m["result"]] = root.get(m["keep"], m["keep"])
    need(len(set(a.asked)) == len(a.asked), "no merge is ever sent twice", a.asked)
    need(not a.rash, "no merge is sent before a lost answer is settled", a.asked)
    need(len(a.asked) <= len(yes), "never more merges than approved", a.asked)
    for keep, gone in a.asked:
        need((root.get(keep, keep), gone) in yes, "only approved pairs are merged", keep, gone, yes)
    need(a.stop_at is None or len(a.asked) <= a.stop_at, "nothing merges after trouble", a.asked)
    fixed = {("companies" if x["object"] == "accounts" else x["object"], x["record_id"],
              a.spelled(x["field"])): x for x in plan.fixes}  # fmt: skip
    for obj, rid, f, was, now, unseen in a.updated:
        x = fixed.get((obj, rid, f))
        if x is None:
            raise Broken(f"only approved fields are written: {obj} {rid} {f}")
        need(now == x["after"] and now, "only approved values are written", obj, rid, f, now)
        need(unseen or was == now or (was or None) == x["before"], "a person's edit is never written over", rid, f, was, x)
    named = told_unread(cleanup.load(where)[1]["parts"]["accounts"]) if a.asked else set()
    looks = [json.loads(x) for x in (where / cleanup.LAST_LOOK).read_text().splitlines()] if a.asked else []
    look = {(x["keep"], x["merge"]): x["records"] for x in looks}
    made: set[str] = set()
    for m in a.merged:
        first = root.get(m["keep"], m["keep"])
        for i in (m["keep"], m["gone"]):
            if i in made:  # made by an earlier merge in this run: its parts were checked then
                continue
            ours = {f for obj, rid, f, *_ in a.updated if rid == i}
            late = {f for rid, f in m["unseen"] if rid == i}
            for f, v in m["values"][i].items():
                if a.names[f] and f not in ours and a.now(v) != a.now(before[i].values.get(f) or ""):
                    need(f in late, "every value a merge replaces is in the before file", first, i, f, v)
            for k in set(a.kinds) - named:
                seen = {*before[i].links.get(k, ()), *look[m["keep"], m["gone"]][i]["links"].get(k, ())}
                was, then = set(before[i].links.get(k, ())), m["links"][i].get(k, set())
                if k == "companies":  # one of our merges can give a linked company a new id: that is no one's change
                    was, then, seen = ({a.now(x) for x in ids} for ids in (was, then, seen))
                need(k in late or k in cleanup.ACTIVITY or was == then,
                     "a company whose links changed since the plan is left alone", i, k)  # fmt: skip
                need(k in late or then <= seen, "every link a merge moves was saved", i, k)
        made.add(m["result"])
    if done is not None and done.status == "applied":
        need(a.stop_at is None, "a run with trouble never reads as finished", done)


def truth(a: Account, plan: cleanup.Plan, conn: sqlite3.Connection, after: cleanup.Outcome, where: Path) -> None:
    """The journal and the result file say what really happened."""
    landed = {m["gone"] for m in a.merged}
    lossy = set(a.lossy)
    rows = cleanup.merges(conn, "acme", plan.run_id)
    for m in rows:
        got = m["merge_id"] in landed
        if m["status"] in ("merged", "merged_check"):
            need(got, "a merge is only called done when it happened", m)
        if m["status"] == "declined":
            need(not (got and a.now(m["merge_id"]) == a.now(m["keep_id"])), "two companies called different stay two", m)
        if m["status"] in ("failed", "skipped_changed", "planned", "blocked"):
            need(not got, "a merge that happened is never called undone", m)
        if m["status"] == "sending":  # nobody can say: only when the record is gone altogether
            need(a.now(m["merge_id"]) not in a.co, "an unknown merge is settled by a check", m)
    if lossy:
        need(any(m["status"] == "merged_check" for m in rows) or a.edits, "lost data is reported", rows)
    need(after.status in ("applied", "stopped"), "no run is left open", after.status)
    with (where / cleanup.RESULT_CSV).open(encoding="utf-8-sig", newline="") as f:
        told = Counter(x["outcome"] for x in csv.DictReader(f))
    need(sum(told.values()) == len(rows) + len(plan.fixes), "every approved change is in the result file", told)
    wrote = {(obj, rid, f) for obj, rid, f, *_ in a.updated}
    for x in wb.rows(conn, "acme", plan.run_id, *wb.STATUSES):
        key = ("companies" if x["object"] == "accounts" else x["object"], x["record_id"],
               a.spelled(x["field"]))  # fmt: skip
        if x["status"] == "written":
            need(key in wrote, "a correction is only called done when it happened", x)
        if x["status"] in ("failed", "skipped_changed", "planned"):
            need(key not in wrote, "a correction that happened is never called undone", x)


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
    ap.add_argument("--crm", choices=CRMS, default="hubspot")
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
