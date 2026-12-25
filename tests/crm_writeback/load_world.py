"""A HubSpot account and a Salesforce org that take new records, for loading CSV files (`crm_writeback.load_run`).

They answer in each API's own shape and share no code with what they test. `trouble` is asked before every call that
would write, and can lose the answer, refuse the call or change the CRM on the side. No network."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlsplit

from gtm_stack.core.client import Request, Response, TransientError

Values = dict[str, Any]
STAGES = (("Discovery", "11", "false", "0.2"), ("Proposal", "12", "false", "0.4"), ("Negotiation", "13", "false", "0.8"),
          ("Closed Won", "closedwon", "true", "1.0"), ("Closed Lost", "closedlost", "true", "0.0"))  # fmt: skip


def reply(body: Any, status: int = 200) -> Response:
    return Response(status, {}, json.dumps(body).encode())


class World:
    crm = ""
    batch = 0
    kinds: ClassVar[Mapping[str, str]] = {}  # the API's word for a kind -> ours

    def __init__(self) -> None:
        self.recs: dict[str, dict[str, Values]] = {k: {} for k in ("accounts", "contacts", "opportunities", "leads")}
        self.at: dict[str, dict[str, str]] = {k: {} for k in self.recs}  # each record's company
        self.next = 0
        self.calls: list[tuple[str, str]] = []
        self.added: list[tuple[str, str]] = []
        self.updated: list[tuple[str, str, str, Any, Any]] = []
        self.creates = 0
        self.stages = STAGES
        self.hidden: set[str] = set()  # fields this user may not see
        self.locked: set[str] = set()  # fields nobody may write
        self.trouble: Callable[[str, Any], Response | str | None] = lambda what, rows: None
        self.no_trace = False

    def new_id(self, kind: str) -> str:
        self.next += 1
        return str(900_000 + self.next)

    def put(self, kind: str, values: Values, company: str = "", i: str = "") -> str:
        i = i or self.new_id(kind)
        self.recs[kind][i] = {k: v for k, v in values.items() if v not in (None, "")}
        self.at[kind][i] = company
        return i

    def writing(self, what: str, rows: list[Any], do: Callable[[], Response]) -> Response:
        """`landed` loses the answer after the write, `lost` before it, and a response is given instead of writing."""
        said = self.trouble(what, rows)
        if isinstance(said, Response):
            return said
        if said == "lost":
            raise TransientError("no answer")
        done = do()
        if said == "landed":
            raise TransientError("no answer")
        if said == "cut":  # not even JSON
            return Response(200, {}, b'[{"id": "1')
        return reply("<html>", 200) if said == "garbled" else done

    def answer(self, method: str, path: str, query: dict[str, str], body: Any) -> Response:
        raise NotImplementedError

    def send(self, request: Request, timeout: float) -> Response:
        parts = urlsplit(request.url)
        self.calls.append((request.method, parts.path))
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        return self.answer(request.method, parts.path, query, json.loads(request.body) if request.body else None)


HUB: dict[str, dict[str, str]] = {
    "accounts": {"name": "string", "domain": "string", "industry": "string", "numberofemployees": "number",
                 "country": "string", "hs_object_id": "string", "notes_last_updated": "datetime"},
    "contacts": {"firstname": "string", "lastname": "string", "email": "string", "jobtitle": "string", "phone": "phone",
                 "mobilephone": "phone", "hs_lead_status": "string", "hs_email_optout": "read", "company": "string",
                 "associatedcompanyid": "read", "hs_additional_emails": "read", "do_not_contact": "bool",
                 "do_not_call": "bool"},
    "opportunities": {"dealname": "string", "amount": "number", "deal_currency_code": "currency", "closedate": "datetime",
                      "dealstage": "string", "pipeline": "string", "hs_is_closed": "read", "hs_is_closed_won": "read"},
}  # fmt: skip


class Hub(World):
    crm = "hubspot"
    kinds: ClassVar[Mapping[str, str]] = {"companies": "accounts", "contacts": "contacts", "deals": "opportunities",
                                          "0-3": "opportunities"}

    def fields(self, kind: str) -> dict[str, dict[str, Any]]:
        out = {}
        for n, t in HUB[kind].items():
            if n not in self.hidden:
                locked = t == "read" or n in self.locked
                out[n] = {"name": n, "type": {"read": "string", "phone": "string", "currency": "enumeration"}.get(t, t),
                          "fieldType": "phonenumber" if t == "phone" else "text",
                          "options": [{"value": "USD"}, {"value": "EUR"}] if t == "currency" else [],
                          "modificationMetadata": {"readOnlyValue": locked}}  # fmt: skip
        return out

    def shown(self, kind: str, i: str, names: list[str]) -> dict[str, Any]:
        v = self.recs[kind][i]
        out: dict[str, Any] = {"id": i, "properties": {n: v.get(n) for n in names if n not in self.hidden}}
        if at := self.at[kind].get(i):
            what = "contact_to_company" if kind == "contacts" else "deal_to_company"
            out["associations"] = {"companies": {"results": [{"id": at, "type": what}]}}
        return out

    def answer(self, method: str, path: str, query: dict[str, str], body: Any) -> Response:
        if path == "/account-info/v3/details":
            return reply({"portalId": 42})
        if path == "/crm/v3/pipelines/deals":
            return reply({"results": [{"id": "default", "label": "Sales Pipeline", "stages": [
                {"id": i, "label": label, "metadata": {"isClosed": closed, "probability": p}}
                for label, i, closed, p in self.stages]}]})  # fmt: skip
        if path == "/crm/v3/schemas":
            return reply({"results": []})
        if found := re.fullmatch(r"/crm/v3/properties/(\w+)(?:/(\w+))?", path):
            fields = self.fields(self.kinds[found[1]])
            if found[2]:
                return reply(fields[found[2]]) if found[2] in fields else reply({}, 404)
            return reply({"results": [] if query else list(fields.values())})
        if path.startswith("/crm/v4/"):
            return reply({"results": []})
        if found := re.fullmatch(r"/crm/objects/2026-09/([\w-]+)/batch/create", path):
            return self.writing("create", body["inputs"], lambda: self.create(self.kinds[found[1]], body["inputs"]))
        kind = self.kinds[path.split("/")[4]]
        if path.endswith("/batch/read"):
            return reply({"results": [self.shown(kind, x["id"], body["properties"]) for x in body["inputs"]
                                      if x["id"] in self.recs[kind]]})  # fmt: skip
        if path.endswith("/batch/update"):
            return self.writing("update", body["inputs"], lambda: self.update(kind, body["inputs"]))
        ids, start = list(self.recs[kind]), int(query.get("after", 0))
        end = start + int(query["limit"])
        return reply({"results": [self.shown(kind, i, query.get("properties", "").split(",")) for i in ids[start:end]]}
                     | ({"paging": {"next": {"after": str(end)}}} if end < len(ids) else {}))  # fmt: skip

    def update(self, kind: str, rows: list[Any]) -> Response:
        for x in rows:
            for n, v in x["properties"].items():
                self.updated.append((kind, x["id"], n, self.recs[kind][x["id"]].get(n), v))
                self.recs[kind][x["id"]][n] = v
        return reply({"results": [{"id": x["id"]} for x in rows]})

    def create(self, kind: str, rows: list[Any]) -> Response:
        self.creates += 1
        taken = {str(v.get("email", "")).lower() for v in self.recs["contacts"].values()} - {""}
        done, bad = [], []
        for x in rows:
            v = dict(x["properties"])
            unknown = set(v) - set(self.fields(kind)) | {n for n in v if self.fields(kind)[n]["modificationMetadata"]
                                                         ["readOnlyValue"]}  # fmt: skip
            code = "VALIDATION_ERROR" if unknown or not v else (
                "CONFLICT" if kind == "contacts" and v.get("email", "").lower() in taken else "")  # fmt: skip
            if code:
                bad.append({"category": code, "context": {"objectWriteTraceId": [x["objectWriteTraceId"]]}})
                continue
            taken |= {v.get("email", "").lower()} - {""}
            company = x["associations"][0]["to"]["id"] if x["associations"] else ""
            assert not company or company in self.recs["accounts"], "linked to a company that is not there"
            if kind == "opportunities":
                stage = next(s for s in self.stages if s[1] == v["dealstage"])
                v |= {"hs_is_closed": stage[2], "hs_is_closed_won": str(stage[3] == "1.0").lower()}
            i = self.put(kind, v, company)
            self.added.append((kind, i))
            done.append({"id": i, "properties": v} | ({} if self.no_trace else {
                "objectWriteTraceId": x["objectWriteTraceId"]}))  # fmt: skip
        return reply({"status": "COMPLETE", "results": done, "errors": bad}, 207 if bad else 201)


SF: dict[str, dict[str, str]] = {
    "accounts": {"Name": "string", "Website": "url", "Industry": "picklist", "NumberOfEmployees": "int",
                 "BillingCountry": "string"},
    "contacts": {"Name": "read", "FirstName": "string", "LastName": "string", "Title": "string", "Email": "email",
                 "Phone": "phone", "MobilePhone": "phone", "AccountId": "reference", "HasOptedOutOfEmail": "boolean",
                 "DoNotCall": "boolean"},
    "leads": {"Name": "read", "Title": "string", "Email": "email", "Phone": "phone", "Company": "string",
              "Status": "string", "HasOptedOutOfEmail": "boolean", "DoNotCall": "boolean"},
    "opportunities": {"Name": "string", "Amount": "currency", "CloseDate": "date", "StageName": "string",
                      "AccountId": "reference", "IsClosed": "read", "IsWon": "read"},
}  # fmt: skip
TRADES = ("Logistics", "Supply", "Roofing", "Foods", "Dental", "Freight", "Plumbing", "Software", "Staffing", "Printing",
          "Steel", "Insurance", "Realty", "Security", "Packaging", "Electric", "Other")  # fmt: skip


class Force(World):
    crm = "salesforce"
    kinds: ClassVar[Mapping[str, str]] = {"Account": "accounts", "Contact": "contacts", "Opportunity": "opportunities",
                                          "Lead": "leads"}
    page = 2000

    def __init__(self) -> None:
        super().__init__()
        self.open: dict[str, list[Any]] = {}

    def new_id(self, kind: str) -> str:
        self.next += 1
        return {"accounts": "001", "contacts": "003", "opportunities": "006", "leads": "00Q"}[kind] + f"{self.next:015}"

    def put(self, kind: str, values: Values, company: str = "", i: str = "") -> str:
        v = dict(values)
        if kind == "contacts":
            v["Name"] = f"{v.get('FirstName') or ''} {v.get('LastName') or ''}".strip()
        if kind in ("contacts", "leads"):
            v = {"HasOptedOutOfEmail": False, "DoNotCall": False} | v
        return super().put(kind, v, company, i)

    def fields(self, kind: str) -> list[dict[str, Any]]:
        return [{"name": n, "type": "string" if t == "read" else t, "updateable": t != "read" and n not in self.locked,
                 "picklistValues": [{"value": x, "active": True} for x in TRADES] if t == "picklist" else []}
                for n, t in SF[kind].items() if n not in self.hidden]  # fmt: skip

    def shown(self, kind: str, i: str, names: list[str]) -> dict[str, Any]:
        v = {**self.recs[kind][i], "Id": i, "AccountId": self.at[kind].get(i) or None}
        return {n: v.get(n) for n in names}

    def answer(self, method: str, path: str, query: dict[str, str], body: Any) -> Response:
        if found := re.search(r"/sobjects/(\w+)/describe$", path):
            return reply({"fields": self.fields(self.kinds[found[1]]), "childRelationships": [{"relationshipName": None}]})
        if path.endswith("/composite/sobjects"):
            rows = body["records"]
            kind = self.kinds[rows[0]["attributes"]["type"]]
            if method == "POST":
                return self.writing("create", rows, lambda: self.create(kind, rows))
            return self.writing("update", rows, lambda: self.update(kind, rows))
        if "q" in query:
            if "FROM OpportunityStage" in query["q"]:
                return reply({"done": True, "records": [
                    {"MasterLabel": label, "ApiName": label, "IsClosed": closed == "true", "IsWon": p == "1.0"}
                    for label, _, closed, p in self.stages]})  # fmt: skip
            found = re.fullmatch(r"SELECT (.*) FROM (\w+)(?: WHERE Id IN \((.*)\))?(?: LIMIT 1)?", query["q"])
            assert found, query["q"]
            kind, names = self.kinds[found[2]], found[1].split(", ")
            assert set(names) <= {"Id", "AccountId", *(f["name"] for f in self.fields(kind))}, names
            ids = found[3].replace("'", "").split(", ") if found[3] else list(self.recs[kind])
            self.open[kind] = [self.shown(kind, i, names) for i in ids if i in self.recs[kind]]
            return self.part(kind, 0)
        kind, start = path.rpartition("/")[2].split("-")
        return self.part(kind, int(start))

    def part(self, kind: str, start: int) -> Response:
        rows, end = self.open[kind], start + self.page
        more = {"nextRecordsUrl": f"/services/data/v61.0/query/{kind}-{end}"} if end < len(rows) else {}
        return reply({"done": not more, "records": rows[start:end], **more})

    def update(self, kind: str, rows: list[Any]) -> Response:
        for x in rows:
            for n, v in x.items():
                if n not in ("attributes", "id"):
                    self.updated.append((kind, x["id"], n, self.recs[kind][x["id"]].get(n), v))
                    self.recs[kind][x["id"]][n] = v
        return reply([{"id": x["id"], "success": True, "errors": []} for x in rows])

    def create(self, kind: str, rows: list[Any]) -> Response:
        self.creates += 1
        out, fields = [], {f["name"]: f for f in self.fields(kind)}
        needs = {"accounts": ("Name",), "contacts": ("LastName",),
                 "opportunities": ("Name", "StageName", "CloseDate")}[kind]  # fmt: skip
        for x in rows:
            v = {n: w for n, w in x.items() if n not in ("attributes", "AccountId")}
            code = "REQUIRED_FIELD_MISSING" if not all(v.get(n) for n in needs) else (
                "INVALID_FIELD_FOR_INSERT_UPDATE" if any(n not in fields or not fields[n]["updateable"] for n in v) else
                "INVALID_OR_NULL_FOR_RESTRICTED_PICKLIST" if v.get("Industry") not in (None, *TRADES) else "")  # fmt: skip
            if code:
                out.append({"success": False, "errors": [{"statusCode": code, "message": "no", "fields": []}]})
                continue
            if kind == "opportunities":
                stage = next(s for s in self.stages if s[0] == v["StageName"])
                v |= {"IsClosed": stage[2] == "true", "IsWon": stage[3] == "1.0"}
            company = x.get("AccountId", "")
            assert not company or company in self.recs["accounts"], "linked to a company that is not there"
            i = self.put(kind, v, company)
            self.added.append((kind, i))
            out.append({"id": i, "success": True, "errors": []})
        return reply(out)


WORLDS: dict[str, type[World]] = {"hubspot": Hub, "salesforce": Force}
