"""HubSpot write-back: batch read and batch update of companies, contacts and deals (CRM v3), 100 records a call.

The key needs, per object written, `crm.objects.<obj>.read` and `.write` and `crm.schemas.<obj>.read`, and
`crm.objects.owners.read` when an owner is written. Batch read is a POST that changes nothing (a declared POST
read); batch update is the only write, and the guard asks a person for each call.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Client

NAME = "hubspot"
OBJECT = {"accounts": "companies", "contacts": "contacts", "opportunities": "deals"}
DIGITS = re.compile(r"\d{1,20}")
KIND = {"string": "text", "number": "number", "bool": "bool", "enumeration": "option"}


class HubSpot:
    crm = NAME
    batch = 100
    owner_fields = frozenset({"hubspot_owner_id"})

    def valid_id(self, rid: str) -> bool:
        return bool(DIGITS.fullmatch(rid))

    def account(self, client: Client, settings: Mapping[str, str]) -> str:
        """The portal id: a run is applied and undone only on the portal it read."""
        portal = crm.dig(client.call("account", "GET", "/account-info/v3/details").json(), "portalId")
        if isinstance(portal, bool) or not DIGITS.fullmatch(str(portal)):
            raise wb.WritebackError("hubspot: the account details gave no portal id")
        return str(portal)

    def schema(self, client: Client, obj: str, names: Sequence[str]) -> dict[str, wb.Field]:
        out = {}
        for name in names:
            try:
                p = client.call("properties", "GET", f"/crm/v3/properties/{OBJECT[obj]}/{name}").json()
            except CallFailed as err:
                if err.status == 404:
                    continue  # absent: check_schema names it
                raise
            options = frozenset(str(o.get("value")) for o in p.get("options") or [] if isinstance(o, dict))
            kind = KIND.get(str(p.get("type")), "other")
            if kind == "option" and (p.get("fieldType") == "checkbox" or not options):
                kind = "text"  # many-option checkboxes and owner-style fields with outside options
            readonly = crm.dig(p, "modificationMetadata", "readOnlyValue") is True or p.get("calculated") is True
            out[name] = wb.Field(name, kind, writable=not readonly, contact=p.get("fieldType") == "phonenumber",
                                 options=options if kind == "option" else frozenset())  # fmt: skip
        return out

    def read(self, client: Client, obj: str, rids: Sequence[str], names: Sequence[str]) -> dict[str, dict[str, Any]]:
        body = {"properties": list(names), "inputs": [{"id": r} for r in rids]}
        reply = client.call(f"read_{OBJECT[obj]}", "POST", f"/crm/v3/objects/{OBJECT[obj]}/batch/read",
                            body=body).json()  # fmt: skip
        out = {}
        for r in reply.get("results") or [] if isinstance(reply, dict) else []:
            rid = crm.text(crm.dig(r, "id"))
            if rid is not None and rid in rids:
                out[rid] = crm.obj(crm.dig(r, "properties"))
        return out

    def active_owners(self, client: Client, ids: Sequence[str]) -> set[str]:
        found = set()
        for owner in ids:
            if not DIGITS.fullmatch(owner):
                continue
            try:
                reply = client.call("owners", "GET", f"/crm/v3/owners/{owner}").json()
            except CallFailed as err:
                if err.status == 404:
                    continue
                raise
            if isinstance(reply, dict) and reply.get("archived") is not True:
                found.add(owner)
        return found

    def update(self, client: Client, obj: str, rows: Mapping[str, Mapping[str, str | None]],
               fields: Mapping[str, wb.Field]) -> dict[str, str | None]:  # fmt: skip
        body = {"inputs": [{"id": rid, "properties": {k: "" if v is None else v for k, v in props.items()}}
                           for rid, props in sorted(rows.items())]}  # fmt: skip
        try:
            reply = client.call(f"update_{OBJECT[obj]}", "POST", f"/crm/v3/objects/{OBJECT[obj]}/batch/update",
                                body=body).json()  # fmt: skip
        except ValueError:
            raise wb.Unknown() from None
        if not isinstance(reply, dict):
            raise wb.Unknown()
        out: dict[str, str | None] = {}
        for e in reply.get("errors") or []:
            code = crm.text(crm.dig(e, "category")) or "error"
            for rid in crm.dig(e, "context", "ids") or [] if isinstance(e, dict) else []:
                out[str(rid)] = code if wb.CODE.fullmatch(code) else "error"
        for r in reply.get("results") or []:
            rid = crm.text(crm.dig(r, "id"))
            if rid is not None and rid in rows:
                out[rid] = None
        return out


ADAPTER = HubSpot()
wb.ADAPTERS[NAME] = ADAPTER
ig.register(ig.Provider(
    "hubspot-write", "crm_write", "HubSpot write-back", "https://api.hubapi.com", ("token",),
    reads={"account": "/account-info/v3/details", "properties": "/crm/v3/properties/", "owners": "/crm/v3/owners/",
           "read_companies": "/crm/v3/objects/companies/batch/read",
           "read_contacts": "/crm/v3/objects/contacts/batch/read", "read_deals": "/crm/v3/objects/deals/batch/read"},
    writes={"update_companies": "/crm/v3/objects/companies/batch/update",
            "update_contacts": "/crm/v3/objects/contacts/batch/update",
            "update_deals": "/crm/v3/objects/deals/batch/update"},
    post_reads=frozenset({"read_companies", "read_contacts", "read_deals"}),
    test=wb.test(ADAPTER), headers=lambda s: {"Authorization": f"Bearer {s['token']}"},
    settings=("fields", "max_records", "score_field", "owner_field"), check_settings=wb.check_settings(NAME),
))  # fmt: skip
