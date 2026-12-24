"""Salesforce write-back: Accounts, Contacts and Opportunities through the sObject Collections API, 200 a call.

Needs a ready access token (secret `token`) for a user with edit access to the allow-listed fields, against the
org's My Domain host (setting `instance_url`). Current values are read with SOQL built only from field names that
passed the naming rules and record ids of exactly 18 letters and digits. The update is the only write, sent with
`allOrNone: false` so each record is answered on its own; the guard asks a person for each call.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import Client
from gtm_stack.crm import salesforce as reader

NAME = "salesforce"
DATA = "/services/data/v61.0"
SOBJECT = reader.SOBJECT
ID = re.compile(r"[A-Za-z0-9]{18}")
KIND = {"date": "date", "datetime": "date",
        "string": "text", "textarea": "text", "url": "text", "reference": "text", "picklist": "option",
        "boolean": "bool", "double": "number", "int": "number", "currency": "number", "percent": "number"}  # fmt: skip
CONTACT_TYPES = frozenset({"email", "phone", "address"})


def _instance(settings: Mapping[str, str]) -> str:
    try:
        return reader.instance(settings.get("instance_url", ""))
    except crm.ImportFailed as err:
        raise ig.IntegrationError(str(err)) from None


def _check(settings: Mapping[str, str]) -> None:
    _instance(settings)
    wb.check_settings(NAME)(settings)


def _ids(ids: Sequence[str]) -> str:
    # Each id matched ID (18 letters and digits) before it gets here, so it can't change the query.
    return ", ".join(f"'{i}'" for i in ids if ID.fullmatch(i))


def wire(value: str | None, f: wb.Field) -> Any:
    """A stored canonical value in the type Salesforce takes: null clears, numbers and booleans as JSON."""
    if value is None:
        return None
    if f.kind == "bool":
        return value == "true"
    if f.kind == "number":
        number = float(value)
        return int(number) if number.is_integer() and "." not in value else number
    return value


class Salesforce:
    crm = NAME
    batch = 200
    owner_fields = frozenset({"OwnerId"})

    def valid_id(self, rid: str) -> bool:
        return bool(ID.fullmatch(rid))

    def account(self, client: Client, settings: Mapping[str, str]) -> str:
        """The org's host: a token only works on its own org, so the host names the org."""
        return _instance(settings).removeprefix("https://")

    def schema(self, client: Client, obj: str, names: Sequence[str]) -> dict[str, wb.Field]:
        reply = wb.reply(client.call("describe", "GET", f"{DATA}/sobjects/{SOBJECT[obj]}/describe"))
        found = {str(f.get("name")).lower(): f for f in crm.dig(reply, "fields") or [] if isinstance(f, dict)}
        out = {}
        for name in names:
            f = found.get(name.lower())
            if f is None:
                continue  # absent: check_schema names it
            kind = KIND.get(str(f.get("type")), "other")
            options = frozenset(str(p.get("value")) for p in f.get("picklistValues") or []
                                if isinstance(p, dict) and p.get("active") is True)  # fmt: skip
            out[name] = wb.Field(name, kind, writable=f.get("updateable") is True and f.get("calculated") is not True,
                                 contact=f.get("type") in CONTACT_TYPES,
                                 options=options if kind == "option" else frozenset())  # fmt: skip
        return out

    def _query(self, client: Client, soql: str) -> list[dict[str, Any]]:
        reply = wb.reply(client.call("query", "GET", f"{DATA}/query", params={"q": soql}))
        records = crm.dig(reply, "records")
        if not isinstance(records, list) or crm.dig(reply, "done") is not True:
            raise wb.WritebackError("salesforce: a lookup gave no complete records list")
        return [r for r in records if isinstance(r, dict)]

    def read(self, client: Client, obj: str, rids: Sequence[str], names: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not _ids(rids):
            return {}
        # Names passed the naming rules; the object comes from SOBJECT, a constant.
        soql = f"SELECT Id, {', '.join(names)} FROM {SOBJECT[obj]} WHERE Id IN ({_ids(rids)})"  # nosec B608
        out = {}
        for r in self._query(client, soql):
            lower = {str(k).lower(): v for k, v in r.items()}
            rid = crm.text(lower.get("id"))
            if rid is not None and rid in rids:
                out[rid] = {n: lower.get(n.lower()) for n in names}
        return out

    def active_owners(self, client: Client, ids: Sequence[str]) -> set[str]:
        if not _ids(ids):
            return set()
        soql = f"SELECT Id FROM User WHERE IsActive = true AND Id IN ({_ids(ids)})"  # nosec B608
        return {str(r.get("Id")) for r in self._query(client, soql)}

    def update(self, client: Client, obj: str, rows: Mapping[str, Mapping[str, str | None]],
               fields: Mapping[str, wb.Field]) -> dict[str, str | None]:  # fmt: skip
        order = sorted(rows)
        records = [{"attributes": {"type": SOBJECT[obj]}, "id": rid,
                    **{k: wire(v, fields[k]) for k, v in rows[rid].items()}} for rid in order]  # fmt: skip
        try:
            reply = client.call("update", "PATCH", f"{DATA}/composite/sobjects",
                                body={"allOrNone": False, "records": records}).json()  # fmt: skip
        except ValueError:
            raise wb.Unknown() from None
        if not isinstance(reply, list) or len(reply) != len(order):
            raise wb.Unknown()
        out: dict[str, str | None] = {}
        for rid, answer in zip(order, reply, strict=True):
            if crm.dig(answer, "success") is True:
                out[rid] = None
            else:
                errors = crm.dig(answer, "errors")
                code = crm.text(crm.dig(errors[0], "statusCode")) if isinstance(errors, list) and errors else None
                out[rid] = code if code and wb.CODE.fullmatch(code) else "error"
        return out


ADAPTER = Salesforce()
wb.ADAPTERS[NAME] = ADAPTER
ig.register(ig.Provider(
    "salesforce-write", "crm_write", "Salesforce write-back", "https://login.salesforce.com", ("token",),
    reads={"describe": f"{DATA}/sobjects/", "query": f"{DATA}/query"},
    writes={"update": f"{DATA}/composite/sobjects"},
    test=wb.test(ADAPTER), headers=lambda s: {"Authorization": f"Bearer {s['token']}"},
    settings=("fields", "max_records", "score_field", "owner_field", "approver", "instance_url"), check_settings=_check,
    base_for=_instance,
))  # fmt: skip
