"""HubSpot and Salesforce holding one of `old_crm`'s companies, answering in each API's own shape, page by page. Only what
reading and emailing ask for. No network."""

from __future__ import annotations

import bisect
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

from gtm_stack.core.client import Request, Response
from tests.scale.old_crm import COMPANY, CONTACT, DEAL, Made

LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)
Rows = dict[str, dict[str, Any]]


def reply(body: Any, status: int = 200) -> Response:
    return Response(status, {}, json.dumps(body).encode())


def when(cell: str) -> str | None:
    return f"{cell.replace(' ', 'T')}:00Z" if cell else None


def number(cell: str) -> float | None:
    digits = re.sub(r"[^\d.]", "", cell)
    return float(digits) if digits else None


def address(cell: str) -> str:
    """What a CRM's own email field keeps: an address, or nothing."""
    return cell.strip() if re.fullmatch(r"\S+@\S+\.\S+", cell.strip()) else ""


class Crm:
    """What both have: the records by kind and id, when each last changed, and every call."""

    def __init__(self, made: Made) -> None:
        self.calls = 0
        self.rows: dict[str, Rows] = {}
        self.at: dict[str, dict[str, datetime]] = {}
        for kind, name, header in (("companies", "companies.csv", COMPANY), ("contacts", "contacts.csv", CONTACT),
                                   ("deals", "deals.csv", DEAL)):  # fmt: skip
            self.rows[kind] = {}
            for cells in made.tables[name][1:]:
                self.put(kind, dict(zip(header, cells, strict=True)), LONG_AGO)

    def put(self, kind: str, row: Mapping[str, str], at: datetime) -> str:
        i, fields = self.record(kind, row)
        self.rows[kind][i] = fields
        self.at.setdefault(kind, {})[i] = at
        return i

    def record(self, kind: str, row: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError

    def answer(self, method: str, path: str, query: dict[str, str], body: Any) -> Response:
        raise NotImplementedError

    def send(self, request: Request, timeout: float) -> Response:
        self.calls += 1
        parts = urlsplit(request.url)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        return self.answer(request.method, parts.path, query, json.loads(request.body) if request.body else None)


class HubSpot(Crm):
    def record(self, kind: str, row: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
        # HubSpot stamps every record itself, keeps numbers in number fields and refuses an address that isn't one.
        same = {"createdate": when(row["Create Date"]) or "2019-01-01T00:00:00Z", "notes_last_updated": when(row["Last Activity Date"])}
        if kind == "companies":
            mine = {"name": row["Company name"], "domain": row["Company Domain Name"], "industry": row["Industry"],
                    "numberofemployees": number(row["Number of Employees"]), "country": row["Country/Region"],
                    "hubspot_owner_id": row["Company owner"]}  # fmt: skip
        elif kind == "contacts":
            mine = {"email": address(row["Email"]), "firstname": row["First Name"], "lastname": row["Last Name"], "jobtitle": row["Job Title"], "phone": row["Phone Number"],
                    "associatedcompanyid": row["Associated Company IDs (Primary)"], "hs_lead_status": row["Lead Status"],
                    "hs_email_optout": "true" if row["Unsubscribed from all email"] == "true" else None}  # fmt: skip
        else:
            mine = {"dealname": row["Deal Name"], "dealstage": row["Deal Stage"], "amount": number(row["Amount"]),
                    "closedate": when(row["Close Date"]), "hs_is_closed": row["Is Closed"],
                    "hs_is_closed_won": row["Is Closed Won"], "closed_lost_reason": row["Closed Lost Reason"],
                    "company": row["Associated Company IDs (Primary)"]}  # fmt: skip
        return row["Record ID"], {**same, **mine}

    def shown(self, kind: str, i: str) -> dict[str, Any]:
        fields = self.rows[kind][i]
        stamp = self.at[kind][i].isoformat().replace("+00:00", "Z")
        out: dict[str, Any] = {"id": i, "properties": {
            **fields, "hs_lastmodifieddate": stamp, "lastmodifieddate": stamp, "hs_object_id": i}}  # fmt: skip
        if at := fields.get("company"):
            out["associations"] = {"companies": {"results": [{"id": at, "type": "deal_to_company"}]}}
        return out

    def answer(self, method: str, path: str, query: dict[str, str], body: Any) -> Response:
        if found := re.fullmatch(r"/crm/v3/objects/contacts/(\d+)", path):
            i = found[1]
            return reply(self.shown("contacts", i)) if i in self.rows["contacts"] else reply({}, 404)
        if path.startswith("/crm/v4/associations/"):
            return reply({"results": [
                {"from": {"id": x["id"]}, "to": [{"toObjectId": at, "associationTypes": [{"typeId": 5}]}]}
                for x in body["inputs"] if (at := self.rows[path.split("/")[4]][x["id"]].get("company"))]})  # fmt: skip
        kind = path.split("/")[4]
        if path.endswith("/search"):
            return self.search(kind, body)
        ids, start = list(self.rows[kind]), int(query.get("after", 0))
        end = start + int(query["limit"])
        return reply({"results": [self.shown(kind, i) for i in ids[start:end]]}
                     | ({"paging": {"next": {"after": str(end)}}} if end < len(ids) else {}))  # fmt: skip

    def search(self, kind: str, body: Any) -> Response:
        """Modified at or after a time, oldest first; or stamped in one millisecond, by id."""
        filters = {f["operator"]: int(f["value"]) for f in body["filterGroups"][0]["filters"]}
        rows = sorted((round(at.timestamp() * 1000), int(i)) for i, at in self.at[kind].items() if i in self.rows[kind])
        if "EQ" in filters:
            some = [r for r in rows if r[0] == filters["EQ"] and r[1] > filters["GT"]]
        else:
            some = rows[bisect.bisect_left(rows, (filters["GTE"], 0)) :]
        page = some[: body["limit"]]
        return reply({"results": [self.shown(kind, str(i)) for _, i in page]}
                     | ({"paging": {"next": {"after": "1"}}} if len(some) > len(page) else {}))  # fmt: skip


PREFIX = {"companies": "001", "contacts": "003", "deals": "006", "leads": "00Q"}
KIND = {"Account": "companies", "Contact": "contacts", "Opportunity": "deals", "Lead": "leads"}


def sf(kind: str, i: str) -> str:
    return PREFIX[kind] + i.rjust(15, "0")


class Salesforce(Crm):
    PAGE = 2000

    def __init__(self, made: Made) -> None:
        super().__init__(made)
        self.open: dict[str, list[dict[str, Any]]] = {}
        self.rows["leads"] = {}
        for n, (company, _, name, title, email, phone, stopped, _) in enumerate(made.tables["expo-leads.csv"][1:], 1):
            i = sf("leads", str(n))
            self.rows["leads"][i] = {
                "Id": i, "Company": company, "Name": name, "Title": title, "Email": email, "Phone": phone, "Status": "Open",
                "HasOptedOutOfEmail": stopped == "yes", "IsConverted": False, "CreatedDate": "2026-11-01T09:00:00Z"}  # fmt: skip
        self.at["leads"] = dict.fromkeys(self.rows["leads"], LONG_AGO)

    def record(self, kind: str, row: Mapping[str, str]) -> tuple[str, dict[str, Any]]:
        i = sf(kind, row["Record ID"])
        same = {"Id": i, "CreatedDate": when(row["Create Date"]) or "2019-01-01T00:00:00Z",
                "LastActivityDate": row["Last Activity Date"][:10] or None}  # fmt: skip
        if kind == "companies":
            mine: dict[str, Any] = {"Name": row["Company name"], "Website": row["Company Domain Name"],
                                    "Industry": row["Industry"]}  # fmt: skip
        elif kind == "contacts":
            mine = {"Email": address(row["Email"]), "FirstName": row["First Name"],
                    "Name": f"{row['First Name']} {row['Last Name']}".strip(), "Title": row["Job Title"], "Phone": row["Phone Number"],
                    "AccountId": sf("companies", row["Associated Company IDs (Primary)"]),
                    "DoNotCall": row["Do Not Call"] == "Yes",
                    "HasOptedOutOfEmail": row["Unsubscribed from all email"] == "true"}  # fmt: skip
        else:
            mine = {"Name": row["Deal Name"], "StageName": row["Deal Stage"], "CloseDate": row["Close Date"][:10] or "2020-01-01",
                    "AccountId": sf("companies", row["Associated Company IDs (Primary)"]), "Amount": number(row["Amount"]),
                    "IsClosed": row["Is Closed"] == "true", "IsWon": row["Is Closed Won"] == "true",
                    "HasOpenActivity": False, "HasOverdueTask": False}  # fmt: skip
        return i, {**same, **mine}

    def answer(self, method: str, path: str, query: dict[str, str], body: Any) -> Response:
        if "q" in query:
            if some := re.fullmatch(r"SELECT .* FROM Contact WHERE Id IN \((.*)\)", query["q"]):
                rows = [r for i in some[1].replace("'", "").split(", ") if (r := self.rows["contacts"].get(i))]
                return reply({"totalSize": len(rows), "done": True, "records": rows})
            if re.fullmatch(r"SELECT .* FROM Contact LIMIT 1", query["q"]):  # may this field be read?
                return reply({"totalSize": 1, "done": True, "records": list(self.rows["contacts"].values())[:1]})
            found = re.fullmatch(r"SELECT .* FROM (\w+)(?: WHERE SystemModstamp >= (\S+))?", query["q"])
            assert found, query["q"]
            kind, since = KIND[found[1]], datetime.fromisoformat(found[2] or "2000-01-01T00:00:00Z")
            rows = [{**row, "SystemModstamp": self.at[kind][i].strftime("%Y-%m-%dT%H:%M:%S.000+0000")}
                    for i, row in self.rows[kind].items() if self.at[kind][i] >= since]  # fmt: skip
            self.open[kind], start = rows, 0
        else:
            path, _, at = path.rpartition("/")
            kind, start = at.split("-")[0], int(at.split("-")[1])
            rows = self.open[kind]
        end = start + self.PAGE
        more = {"nextRecordsUrl": f"{path}/{kind}-{end}"} if end < len(rows) else {}
        return reply({"totalSize": len(rows), "done": not more, "records": rows[start:end], **more})
