"""Two made-up CRMs that hold companies, the people at them, leads and deals, and merge any two of a kind the way
HubSpot and Salesforce say they do. Each keeps its own history, which the code under test never sees."""

from __future__ import annotations

import copy
import json
import random
import re
from collections.abc import Callable, Iterable, Mapping
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

from gtm_stack.core.client import Request, Response, TransientError
from gtm_stack.crm_writeback import hubspot, salesforce
from tests.crm_writeback.stress import Died, _json, _xml

Key = tuple[str, str]  # (kind of record, id)


class World:
    """The records by kind and id, the rows that hang off them, and what really happened."""

    crm = ""
    kinds: ClassVar[Mapping[str, Any]] = {}  # each kind a cleanup knows -> this CRM's word for it
    title: ClassVar[Mapping[str, Any]] = {}

    def __init__(self, r: random.Random | None = None, attack: str = "calm") -> None:
        self.r, self.attack, self.armed = r or random.Random(0), attack, False
        self.recs: dict[str, dict[str, dict[str, str]]] = {k: {} for k in self.kinds}
        self.moved: dict[Key, str] = {}
        self.merged: list[dict[str, Any]] = []
        self.asked: list[tuple[str, str, str]] = []
        self.written: list[tuple[str, str, str, str]] = []
        self.edits: list[tuple[str, str, str, int]] = []  # (kind, id, what, at which call)
        self.sent: list[Request] = []
        self.answers: dict[str, Response] = {}  # part of an address -> the answer it gets instead
        self.calls = self.writes = self.last_read = 0
        self.hidden = 0  # reads left before a merged record is shown whole
        self.short: Key | None = None
        self.lossy: set[Key] = set()
        self.stop_at: int | None = None  # as in `stress.Account`, with the three below
        self.patient = self.r.random() < 0.5
        self.unsure, self.rash = "", False
        self.on_merge: Callable[[], None] = lambda: None

    # what a CRM has to say for itself

    def fields(self, obj: str) -> dict[str, dict[str, Any]]:
        raise NotImplementedError

    def links(self, obj: str, i: str) -> dict[str, set[str]]:
        """What a record is linked to, by kind, as the before file should hold it (labels left out)."""
        raise NotImplementedError

    def join(self, obj: str, keep: str, gone: str, fill: Mapping[str, str]) -> str:
        raise NotImplementedError

    def answer(self, request: Request) -> Response:
        raise NotImplementedError

    def merge_asked(self, request: Request) -> tuple[str, str, str, dict[str, str]] | None:
        raise NotImplementedError

    def drop_link(self, obj: str, i: str) -> bool:
        raise NotImplementedError

    def add_link(self, obj: str, i: str) -> str:
        raise NotImplementedError

    # what is the same for both

    def editable(self, obj: str) -> set[str]:
        return {n for n, ok in self.fields(obj).items() if ok.get("mine")}

    def now(self, obj: str, i: str) -> str:
        while (obj, i) in self.moved:
            i = self.moved[obj, i]
        return i

    def edit(self) -> None:
        """Someone at the business changes, links or deletes a record."""
        r = self.r
        every = sorted((o, i) for o, rows in self.recs.items() for i in rows)
        if not every:
            return
        obj, i = r.choice(every)
        what = r.random()
        if what < 0.55:
            f = r.choice(sorted(self.plain(obj)))
            self.recs[obj][i][f] = r.choice(("", "edited", "edited 2"))
        elif what < 0.7:
            f = r.choice(sorted(self.noes(obj)) or [self.title[obj]])
            self.recs[obj][i][f] = "true" if self.noes(obj) else "Renamed"
        elif what < 0.9:
            f = self.add_link(obj, i)
        else:
            f = "deleted"
            self.delete(obj, i)
        self.edits.append((obj, i, f, self.calls))

    def plain(self, obj: str) -> set[str]:
        """Fields with nothing special about them."""
        raise NotImplementedError

    def noes(self, obj: str) -> set[str]:
        """Yes or no fields where a yes means "leave me alone"."""
        raise NotImplementedError

    def delete(self, obj: str, i: str) -> None:
        raise NotImplementedError

    def unseen(self, *keys: Key) -> bool:
        """Whether someone changed one of these after the code last looked: no program can know before it writes."""
        return any((o, i) in keys and at >= self.last_read for o, i, _, at in self.edits)

    def merge(self, obj: str, keep: str, gone: str, fill: Mapping[str, str]) -> str:
        sides = {i: (dict(self.recs[obj][i]), copy.deepcopy(self.links(obj, i))) for i in (keep, gone)}
        unseen = self.unseen((obj, keep), (obj, gone))
        new = self.join(obj, keep, gone, fill)
        a, full = self.attack, [n for n in sorted(self.plain(obj)) if self.recs[obj][new].get(n)]
        if a in ("loses", "everything") and self.r.random() < (0.3 if a == "loses" else 0.03):
            lost = self.r.random() < 0.5 and self.drop_link(obj, new)
            if not lost and full:
                self.recs[obj][new][self.r.choice(full)], lost = "", True
            if lost and not unseen:
                self.lossy.add((obj, new))
                self.stop_at = len(self.asked)
        if a in ("slow", "everything"):
            self.hidden, self.short = self.r.choice((0, 0, 3, 9, 90)), (obj, new)
        self.merged.append({"obj": obj, "keep": keep, "gone": gone, "result": new, "sides": sides, "unseen": unseen})
        self.on_merge()
        return new

    def send(self, request: Request, timeout: float) -> Response:
        r, a = self.r, self.attack
        self.calls += 1
        self.sent.append(request)
        for part, reply in self.answers.items():
            if part in request.url:
                return reply
        asked = self.merge_asked(request)
        write = asked is not None or request.method == "PATCH" or request.url.endswith("/batch/update")
        self.writes += write
        if self.unsure and not write and self.unsure in request.url:
            self.unsure = ""
        if asked:
            self.rash |= bool(self.unsure)
            self.asked.append(asked[:3])
        if self.armed:
            if a in ("edits", "everything") and r.random() < 0.04:
                self.edit()
            if a in ("crash", "everything") and r.random() < (0.02 if a == "crash" else 0.003):
                if r.random() < 0.5:
                    self.answer(request)  # it landed, and nobody heard
                raise Died
            if a in ("faults", "everything") and r.random() < (0.03 if a == "faults" else 0.006):
                return self._fault(request, bool(asked), write)
        return self.answer(request)

    def _fault(self, request: Request, merge: bool, write: bool) -> Response:
        kind = self.r.choice(("503", "503-landed", "429", "400", "text", "list", "empty", "403", "silent"))
        if write and kind in ("503-landed", "text", "list", "empty", "silent"):
            self.answer(request)
        if merge:
            if kind == "429":
                self.asked.pop()
            if kind not in ("400", "403"):
                if not self.patient:
                    self.stop_at = len(self.asked)
                elif kind != "429":
                    self.unsure = self.asked[-1][2]
        if kind == "silent":
            raise TransientError("network: reset")
        code = {"503": 503, "503-landed": 503, "429": 429, "400": 400, "403": 403}.get(kind, 200)
        return Response(code, {}, {"text": b"<html>", "list": b"[]", "empty": b"{}"}.get(kind, b'{"category": "ERROR"}'))

    def shown(self, obj: str, i: str, ids: Iterable[str]) -> list[str]:
        """What a read answers with: for a while after a merge, not all of it."""
        out = sorted(ids)
        if (obj, i) == self.short and self.hidden > 0:
            self.hidden -= 1
            return out[:-1]
        return out


TEXT = {"type": "string", "fieldType": "text", "mine": True}
CALC = {"type": "string", "fieldType": "text", "calculated": True}


class Hub(World):
    """HubSpot: a graph of associations, a new id after each merge, and no rule for a contact's opt-out."""

    crm = "hubspot"
    kinds: ClassVar[Mapping[str, Any]] = {"accounts": "companies", "contacts": "contacts", "opportunities": "deals"}
    title: ClassVar[Mapping[str, Any]] = {"accounts": "name", "contacts": "lastname", "opportunities": "dealname"}
    known: ClassVar[Mapping[str, Any]] = {
        "accounts": {"name": TEXT, "domain": TEXT, "city": TEXT, "phone": TEXT, "lifecyclestage": TEXT,
                     "createdate": CALC},
        "contacts": {"firstname": TEXT, "lastname": TEXT, "email": TEXT, "hs_additional_emails": TEXT, "phone": TEXT,
                     "jobtitle": TEXT, "company": TEXT, "associatedcompanyid": TEXT, "hs_email_optout": TEXT,
                     "how_to_reach": TEXT, "lifecyclestage": TEXT, "salesforcecontactid": TEXT,
                     "do_not_contact": TEXT, "marketing_consent": TEXT, "hs_lead_status": TEXT, "createdate": CALC,
                     "num_associated_deals": CALC},
        "opportunities": {"createdate": CALC, "dealname": TEXT, "amount": TEXT, "deal_currency_code": TEXT, "closedate": TEXT,
                          "dealstage": TEXT, "hs_is_closed": CALC, "hs_is_closed_won": CALC, "description": TEXT,
                          "salesforceopportunityid": TEXT, "hs_salesforceopportunityid": TEXT}}  # fmt: skip
    leaves = ("notes", "tasks", "tickets", "quotes")
    unknown = "widgets"  # a kind of record HubSpot moves in a merge, and answers nothing about
    closed: ClassVar[Mapping[str, int]] = {"invoices": 403}
    page = 2

    def __init__(self, r: random.Random | None = None, attack: str = "calm") -> None:
        super().__init__(r, attack)
        self.edges: dict[frozenset[Key], set[str]] = {}  # two records, and the labels their link carries
        self.new_ids = True
        self.keeps_label = True  # whether a link's label survives the merge of the company it goes to

    def fields(self, obj: str) -> dict[str, dict[str, Any]]:
        return dict(self.known[obj])

    def plain(self, obj: str) -> set[str]:
        return {"accounts": {"city", "phone"}, "contacts": {"jobtitle", "phone"}, "opportunities": {"description"}}[obj]

    def noes(self, obj: str) -> set[str]:
        return {"hs_email_optout"} if obj == "contacts" else set()

    def tie(self, a: Key, b: Key, label: str = "") -> None:
        self.edges.setdefault(frozenset((a, b)), set()).update({label} - {""})

    def _near(self, me: Key) -> Iterable[tuple[Key, set[str]]]:
        for pair, labels in self.edges.items():
            if me in pair:
                yield next(iter(pair - {me})), labels

    def links(self, obj: str, i: str) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {}
        for (o, x), _ in self._near((obj, i)):
            out.setdefault(self.kinds.get(o, o), set()).add(x)
        return out

    def add_link(self, obj: str, i: str) -> str:
        kind = self.r.choice(self.leaves)
        self.tie((obj, i), (kind, str(self.r.randint(800_000, 899_999))))
        return kind

    def drop_link(self, obj: str, i: str) -> bool:
        some = sorted((x for x, _ in self._near((obj, i)) if x[0] in self.leaves))
        if some:
            del self.edges[frozenset(((obj, i), self.r.choice(some)))]
        return bool(some)

    def delete(self, obj: str, i: str) -> None:
        del self.recs[obj][i]
        for (o, x), _ in list(self._near((obj, i))):  # whatever was linked to it has changed too
            self.edits.append((o, x, "a link", self.calls))
        for j, c in self.recs["contacts"].items() if obj == "accounts" else ():
            if c.get("associatedcompanyid") == i:
                c["associatedcompanyid"] = ""
                self.edits.append(("contacts", j, "associatedcompanyid", self.calls))
        self.edges = {p: v for p, v in self.edges.items() if (obj, i) not in p}

    def merge_asked(self, request: Request) -> tuple[str, str, str, dict[str, str]] | None:
        path = urlsplit(request.url).path
        if obj := next((o for o, at in hubspot.MERGE.items() if at == path), None):
            body = json.loads(request.body or b"{}")
            return obj, body["primaryObjectId"], body["objectIdToMerge"], {}
        return None

    def join(self, obj: str, keep: str, gone: str, fill: Mapping[str, str]) -> str:
        a, b = self.recs[obj].pop(keep), self.recs[obj].pop(gone)
        new = str(700_000 + len(self.merged)) if self.new_ids else keep
        out = {n: a.get(n) or b.get(n, "") for n in {*a, *b}}
        stages = ("", "lead", "customer")
        if obj != "opportunities":
            out["lifecyclestage"] = max(a.get("lifecyclestage", ""), b.get("lifecyclestage", ""), key=stages.index)
        if obj == "contacts":
            mails = {x for c in (a, b) for x in (c.get("email", ""), *c.get("hs_additional_emails", "").split(";"))}
            out["hs_additional_emails"] = ";".join(sorted(mails - {"", out.get("email", "")}))
        if obj == "opportunities":
            closed(out)
        if days := {x["createdate"] for x in (a, b) if x.get("createdate")}:
            out["createdate"] = min(days)
        self.recs[obj][new] = out
        old, self.edges = self.edges, {}
        for pair, labels in old.items():
            to = {(o, new) if (o, x) in ((obj, keep), (obj, gone)) else (o, x) for o, x in pair}
            if len(to) == 2:
                lose = (obj, gone) in pair or (obj == "accounts" and (obj, keep) in pair and not self.keeps_label)
                self.edges.setdefault(frozenset(to), set()).update(set() if lose else labels)
        for c in self.recs["contacts"].values() if obj == "accounts" else ():
            if c.get("associatedcompanyid") in (keep, gone):
                c["associatedcompanyid"] = new if self.keeps_label else ""
        self.moved |= {(obj, i): new for i in (keep, gone) if i != new}
        return new

    def answer(self, request: Request) -> Response:
        url = urlsplit(request.url)
        path, parts, query = url.path, url.path.strip("/").split("/"), parse_qs(url.query)
        body = json.loads(request.body or b"{}")
        obj = {v: k for k, v in self.kinds.items()}
        if asked := self.merge_asked(request):
            o, keep, gone, _ = asked
            if keep == gone or not {keep, gone} <= set(self.recs[o]):
                return Response(400, {}, b'{"category": "VALIDATION_ERROR"}')
            return _json({"id": self.merge(o, keep, gone, {})})
        if path == "/crm/v3/schemas":
            return _json({"results": []})
        if path == "/account-info/v3/details":
            return _json({"portalId": 1})
        if parts[2] == "properties":
            some = {n: {"name": n, **p} for n, p in self.fields(obj[parts[3]]).items()}
            if len(parts) > 4:
                return _json(some[parts[4]]) if parts[4] in some else Response(404, {}, b"{}")
            return _json({"results": [] if query.get("dataSensitivity") else list(some.values())})
        if parts[1:3] == ["v4", "objects"]:
            o, i, kind = obj[parts[3]], parts[4], parts[6]
            if i not in self.recs[o]:
                return Response(404, {}, b"{}")
            if kind in self.closed or kind not in (*hubspot.LINKS, *self.leaves, "line_items"):
                return Response(self.closed.get(kind, 400), {}, b"{}")
            to, more = self._to(o, i, kind, int(query.get("after", ["0"])[0]))
            return _json({"results": to, **more})
        if parts[1:3] == ["v4", "associations"]:
            rows, errors = [], []
            for x in body["inputs"]:
                to, more = self._to(obj[parts[3]], x["id"], parts[4], int(x.get("after", 0)))
                if to:
                    rows.append({"from": {"id": x["id"]}, "to": to, **more})
                else:
                    errors.append({"subCategory": "crm.associations.NO_ASSOCIATIONS_FOUND"})
            return _json({"results": rows, "errors": errors})
        o = obj[parts[3]]
        if len(parts) == 4:
            return _json({"results": [{"id": i} for i in sorted(self.recs[o])[:1]]})
        if len(parts) == 5:
            i = self.now(o, parts[4])
            return _json({"id": i}) if i in self.recs[o] else Response(404, {}, b"{}")
        if parts[5] == "read":
            self.last_read = self.calls
            return _json({"results": [{"id": x["id"], "properties": {
                p: self.recs[o][x["id"]].get(p) for p in body["properties"]}} for x in body["inputs"]
                if x["id"] in self.recs[o]]})  # fmt: skip
        done = [x for x in body["inputs"] if x["id"] in self.recs[o]]
        for x in done:
            self.recs[o][x["id"]] |= x["properties"]
            self.written += [(o, x["id"], f, v) for f, v in x["properties"].items()]
        return _json({"results": [{"id": x["id"]} for x in done]})

    def _to(self, o: str, i: str, kind: str, start: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        near = {x: labels for (k, x), labels in self._near((o, i)) if self.kinds.get(k, k) == kind}
        ids = self.shown(o, i, near)
        some, end = ids[start:start + self.page], start + self.page
        return [{"toObjectId": x, "associationTypes": [{"label": v} for v in (*sorted(near[x]), None)]} for x in some], (
            {"paging": {"next": {"after": str(end)}}} if end < len(ids) else {})  # fmt: skip


def closed(deal: dict[str, str]) -> None:
    """HubSpot works out from its stage whether a deal is over."""
    deal["hs_is_closed"] = str(deal.get("dealstage", "").startswith("closed")).lower()
    deal["hs_is_closed_won"] = str(deal.get("dealstage") == "closedwon").lower()


def sf(kind: str, n: object) -> str:
    return {"accounts": "001", "contacts": "003", "leads": "00Q"}.get(kind, "0AA") + str(n).rjust(15, "0")


def _f(kind: str = "string", **more: Any) -> dict[str, Any]:
    return {"type": kind, "updateable": True, "mine": True, **more}


class Force(World):
    """A Salesforce org: rows that point at one record each, one kept id, SOAP merges, no filled gaps."""

    crm = "salesforce"
    kinds: ClassVar[Mapping[str, Any]] = {"accounts": "Account", "contacts": "Contact", "leads": "Lead"}
    title: ClassVar[Mapping[str, Any]] = {"accounts": "Name", "contacts": "Name", "leads": "Name"}
    person: ClassVar[Mapping[str, Any]] = {"Name": {"type": "string"}, "FirstName": _f(compoundFieldName="Name"),
              "LastName": _f(compoundFieldName="Name"), "Email": _f("email"), "Phone": _f("phone"), "Title": _f(),
              "Description": _f(), "HasOptedOutOfEmail": _f("boolean"), "DoNotCall": _f("boolean"),
              "Email_Consent__c": _f(), "IndividualId": _f("reference"), "Outside_Id__c": _f(externalId=True), "Locked__c": {"type": "string"},
              "Number__c": {"type": "string", "autoNumber": True}}  # fmt: skip
    known: ClassVar[Mapping[str, Any]] = {
        "accounts": {"Name": _f(), "Website": _f(), "BillingCity": _f(), "Description": _f(),
                     "ParentId": _f("reference")},
        "contacts": {**person, "AccountId": _f("reference"), "ReportsToId": _f("reference")},
        "leads": {**person, "Company": _f(), "IsConverted": {"type": "boolean"}, "IsUnreadByOwner": _f("boolean")}}
    lists: ClassVar[Mapping[str, Any]] = {"accounts": ("Tasks", "Cases", "Contacts", "AccountContactRelations",
                                                            "PendingOrderSummaries"),
             "contacts": ("Tasks", "Cases", "CampaignMembers", "OpportunityContactRoles", "AccountContactRelations",
                          "PendingOrderSummaries"),
             "leads": ("Tasks", "CampaignMembers")}  # fmt: skip
    page = 2

    def __init__(self, r: random.Random | None = None, attack: str = "calm") -> None:
        super().__init__(r, attack)
        # Each row belongs to one record. A tie also has what it ties the record to, and how.
        self.rows: dict[str, dict[str, dict[str, str]]] = {k: {} for some in self.lists.values() for k in some}
        self.hides: frozenset[str] = frozenset()  # fields this user may not see
        self.alone = {"PendingOrderSummaries"}  # lists answered for one record and refused for two, as seen live
        self.users: dict[str, str] = {}  # a portal user's id -> the contact it signs in as
        self.next = 0
        self.pages: dict[str, Any] = {}

    def fields(self, obj: str) -> dict[str, dict[str, Any]]:
        return {n: f for n, f in self.known[obj].items() if n not in self.hides}

    def plain(self, obj: str) -> set[str]:
        return {"Description", "BillingCity"} if obj == "accounts" else {"Description", "Title"}

    def noes(self, obj: str) -> set[str]:
        return set() if obj == "accounts" else {"HasOptedOutOfEmail", "DoNotCall"}

    def row(self, kind: str, of: Key, to: str = "", how: str = "") -> str:
        self.next += 1
        self.rows[kind][rid := sf("", self.next)] = {"kind": of[0], "of": of[1], "to": to, "how": how}
        return rid

    def _rows(self, obj: str, i: str, kind: str) -> dict[str, dict[str, str]]:
        """The rows of one list of one record."""
        if kind == "Contacts":
            return {c: {} for c, v in self.recs["contacts"].items() if v.get("AccountId") == i}
        if kind == "ChildAccounts":
            return {c: {} for c, v in self.recs["accounts"].items() if v.get("ParentId") == i}
        some = self.rows[kind].items()
        if (obj, kind) == ("accounts", "AccountContactRelations"):
            return {x: {**v, "to": v["of"]} for x, v in some if v["to"] == i}
        return {x: v for x, v in some if (v["kind"], v["of"]) == (obj, i)}

    def links(self, obj: str, i: str) -> dict[str, set[str]]:
        out = {k: {v["to"] if obj != "accounts" and v.get("to") else x for x, v in rows.items()}
               for k in self.lists[obj] if (rows := self._rows(obj, i, k))}  # fmt: skip
        up = self.recs[obj][i].get("ParentId")
        if near := {*self._rows(obj, i, "ChildAccounts"), *([up] if up else [])} if obj == "accounts" else ():
            out["companies"] = set(near)
        if users := {u for u, c in self.users.items() if c == i}:
            out["Users"] = users
        if under := {c for c, v in self.recs["contacts"].items() if v.get("ReportsToId") == i}:
            out["people reporting to them"] = under
        return out

    def add_link(self, obj: str, i: str) -> str:
        self.row("Tasks", (obj, i))
        return "Tasks"

    def drop_link(self, obj: str, i: str) -> bool:
        some = sorted(x for k in ("Tasks", "Cases") if k in self.lists[obj] for x in self._rows(obj, i, k))
        if some:
            x = self.r.choice(some)
            for rows in self.rows.values():
                rows.pop(x, None)
        return bool(some)

    def delete(self, obj: str, i: str) -> None:
        del self.recs[obj][i]
        for rows in self.rows.values():
            for x in [x for x, v in rows.items() if i in (v["of"], v["to"])]:
                del rows[x]
        for o in ("accounts", "contacts"):
            for j, c in self.recs[o].items():
                for f in ("ParentId", "ReportsToId", "AccountId"):
                    if c.get(f) == i:
                        c[f] = ""
                        self.edits.append((o, j, f, self.calls))

    def merge_asked(self, request: Request) -> tuple[str, str, str, dict[str, str]] | None:
        if "/Soap/" not in request.url:
            return None
        o, p = "{urn:sobject.partner.soap.sforce.com}", "{urn:partner.soap.sforce.com}"
        top = ElementTree.fromstring((request.body or b"").decode())
        master = top.find(f".//{p}masterRecord")
        assert master is not None
        cells = {x.tag.removeprefix(o): x.text or "" for x in master}
        kind = next(k for k, v in self.kinds.items() if v == cells["type"])
        (gone,) = [str(x.text) for x in top.iter(f"{p}recordToMergeIds")]
        return kind, cells["Id"], gone, {k: v for k, v in cells.items() if k not in ("type", "Id")}

    def refused(self, obj: str, keep: str, gone: str) -> str:
        """Why Salesforce itself turns a merge down."""
        if keep == gone or not {keep, gone} <= set(self.recs[obj]):
            return "ENTITY_IS_DELETED"
        a, b = self.recs[obj][keep], self.recs[obj][gone]
        if obj == "leads" and "true" in (a["IsConverted"], b["IsConverted"]):
            return "CANNOT_UPDATE_CONVERTED_LEAD"
        if obj == "contacts" and gone in self.users.values():
            return "PORTAL_USER_ALREADY_EXISTS_FOR_CONTACT"
        if obj == "accounts" and {v["to"] for v in self._rows(obj, keep, "AccountContactRelations").values()} & {
                v["to"] for v in self._rows(obj, gone, "AccountContactRelations").values()}:  # fmt: skip
            return "DUPLICATE_VALUE"
        up = {i: c.get("ReportsToId" if obj == "contacts" else "ParentId", "") for i, c in self.recs[obj].items()}
        at, up = keep, {i: keep if p == gone else p for i, p in up.items() if i != gone}
        for _ in up:
            at = up.get(at, "")
        return "CIRCULAR_DEPENDENCY" if at else ""

    def join(self, obj: str, keep: str, gone: str, fill: Mapping[str, str]) -> str:
        self.recs[obj][keep] |= fill
        if obj == "leads":  # as a live org does
            self.recs[obj][keep]["IsUnreadByOwner"] = "false"
        if obj != "accounts":
            self.recs[obj][keep]["Name"] = named(self.recs[obj][keep])
        del self.recs[obj][gone]
        for c in (*self.recs["contacts"].values(), *self.recs["accounts"].values()):
            c |= {f: keep for f in ("ParentId", "ReportsToId", "AccountId") if c.get(f) == gone}
        for rows in self.rows.values():
            for x, v in list(rows.items()):
                v |= {k: keep for k in ("of", "to") if v[k] == gone}
                if v["to"] and any(w is not v and (w["of"], w["to"]) == (v["of"], v["to"]) for w in rows.values()):
                    del rows[x]  # two entries of one person in one campaign become one
        self.moved[obj, gone] = keep
        return keep

    def answer(self, request: Request) -> Response:
        url = urlsplit(request.url)
        path = url.path
        if "Idempotency-Key" in request.headers:  # as a live org does
            return Response(400, {}, b'[{"errorCode": "IDEMPOTENCY_NOT_SUPPORTED"}]')
        if asked := self.merge_asked(request):
            obj, keep, gone, fill = asked
            if why := self.refused(obj, keep, gone):
                return _xml(f"<success>false</success><errors><statusCode>{why}</statusCode></errors>")
            self.merge(obj, keep, gone, fill)
            return _xml(f"<id>{keep}</id><success>true</success>")
        of = {v: k for k, v in self.kinds.items()}
        if path.endswith("/describe"):
            return _json(self.describe(of[path.split("/")[-2]]))
        if request.method == "PATCH":
            out = []
            for x in json.loads(request.body or b"{}")["records"]:
                obj, i = of[x.pop("attributes")["type"]], x.pop("id")
                if i in self.recs[obj]:
                    self.recs[obj][i] |= {k: "" if v is None else str(v) for k, v in x.items()}
                    self.written += [(obj, i, f, str(v)) for f, v in x.items()]
                out.append({"success": i in self.recs[obj], "errors": []})
            return _json(out)
        if path.rsplit("/", 1)[-1] in self.pages:
            return _json(self.pages[path.rsplit("/", 1)[-1]])
        q = parse_qs(url.query)["q"][0]
        kind = re.findall(r" FROM (\w+)(?: WHERE Id IN| WHERE ContactId IN| WHERE ReportsToId IN| LIMIT)", q)[-1]
        ids = re.findall(r"'(\w{18})'", q)
        if kind == "User":
            return _json({"done": True, "records": [{"Id": u, "ContactId": c} for u, c in self.users.items() if c in ids]})
        obj = of[kind]
        if " WHERE ReportsToId IN" in q:
            return _json({"done": True, "records": [{"Id": i, "ReportsToId": v["ReportsToId"]} for i, v in
                                                    self.recs[obj].items() if v.get("ReportsToId") in ids]})  # fmt: skip
        if q.endswith("LIMIT 1"):
            return _json({"done": True, "records": [{"Id": i} for i in sorted(self.recs[obj])[:1]]})
        if "MasterRecordId" in q:
            into = self.moved.get((obj, ids[0]))
            known = into or ids[0] in self.recs[obj]
            return _json({"done": True, "records": [{"Id": ids[0], "IsDeleted": bool(into), "MasterRecordId": into or None}]
                          if known else []})  # fmt: skip
        some = [i for i in ids if i in self.recs[obj]]
        if "(SELECT" in q:
            asked_for = re.findall(r"\(SELECT ([\w, ]+) FROM (\w+)(?: WHERE IsDeleted = false)?\)", q)
            if not {k for _, k in asked_for} <= {*self.lists[obj], "ChildAccounts"}:
                return Response(400, {}, b'[{"errorCode": "INVALID_FIELD"}]')
            if len(ids) > 1 and {k for _, k in asked_for} & self.alone:
                return Response(400, {}, b'[{"errorCode": "UNSUPPORTED_QUERY"}]')
            return _json({"done": True, "records": [
                {"Id": i} | {k: self._list(obj, i, k, cols.split(", ")) for cols, k in asked_for} for i in some]})  # fmt: skip
        self.last_read = self.calls
        names = q.split("SELECT Id, ")[1].split(" FROM ")[0].split(", ")
        types = {n: f["type"] for n, f in self.fields(obj).items()}
        return _json({"done": True, "records": [{"Id": i, **{
            n: (v == "true") if types[n] == "boolean" else v or None
            for n in names for v in (self.recs[obj][i].get(n, ""),)}} for i in some]})  # fmt: skip

    def describe(self, obj: str) -> dict[str, Any]:
        lists = [{"childSObject": k.removesuffix("s"), "field": "X", "relationshipName": k} for k in self.lists[obj]]
        lists += [{"childSObject": "User", "field": "ContactId", "relationshipName": None},
                  {"childSObject": "Contact", "field": "ReportsToId", "relationshipName": None}] * (obj == "contacts")
        lists += [{"childSObject": "TopicAssignment", "field": "EntityId", "relationshipName": "TopicAssignments"}]
        return {"fields": [{"name": "Id", "type": "id"}, *({"name": n, **f} for n, f in self.fields(obj).items())],
                "childRelationships": lists}  # fmt: skip

    def _list(self, obj: str, i: str, kind: str, cols: list[str]) -> Any:
        rows = self._rows(obj, i, kind)
        if not (ids := self.shown(obj, i, rows)):
            return None
        out = [{"Id": x, **({cols[1]: rows[x]["to"]} if len(cols) > 1 else {}),
                **({cols[2]: rows[x]["how"] or None} if len(cols) > 2 else {})} for x in ids]  # fmt: skip
        return self._page(out)

    def _page(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        some, rest = rows[:self.page], rows[self.page:]
        if not rest:
            return {"done": True, "records": some}
        self.pages[cursor := f"01g{len(self.pages)}"] = None
        self.pages[cursor] = self._page(rest)
        return {"done": False, "records": some, "nextRecordsUrl": f"{salesforce.DATA}/query/{cursor}"}


def named(v: Mapping[str, str]) -> str:
    return " ".join(x for x in (v.get("FirstName"), v.get("LastName")) if x)


WORLDS: dict[str, type[World]] = {"hubspot": Hub, "salesforce": Force}
