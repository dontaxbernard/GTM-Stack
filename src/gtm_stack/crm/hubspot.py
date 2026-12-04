"""HubSpot, read-only: companies, contacts and deals from the CRM v3 objects API, 100 a page.

Auth is a service key (or a legacy private-app token) with the `crm.objects.companies.read`,
`crm.objects.contacts.read` and `crm.objects.deals.read` scopes (sent as `Authorization: Bearer`).
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import Client, Monitor, Transport

BASE_URL = "https://api.hubapi.com"
OBJECTS = {  # operation -> (path, properties)
    "list_companies": ("/crm/v3/objects/companies",
                       "name,domain,industry,numberofemployees,country,hubspot_owner_id"),
    "list_contacts": ("/crm/v3/objects/contacts", "email,jobtitle,associatedcompanyid"),
    "list_deals": ("/crm/v3/objects/deals",
                   "dealstage,amount,createdate,closedate,hs_is_closed,hs_is_closed_won,closed_lost_reason"),
}  # fmt: skip


def _company(record: Mapping[str, Any], primary: str) -> str | None:
    """The primary associated company (association type `primary`), else the lowest company id, else None.
    HubSpot can list one company twice (primary and unlabeled) in no documented order, so "first" is not used."""
    links = crm.dig(record, "associations", "companies", "results")
    links = [x for x in links if crm.text(crm.dig(x, "id"))] if isinstance(links, list) else []
    best = [x for x in links if crm.dig(x, "type") == primary] or links
    ids = sorted({str(crm.dig(x, "id")).strip() for x in best}, key=lambda i: (len(i), i))  # numeric order
    return ids[0] if ids else None


def _list(client: Client, operation: str, max_pages: int) -> list[Mapping[str, Any]]:
    path, properties = OBJECTS[operation]
    obj = operation.removeprefix("list_")
    params = {"limit": "100", "properties": properties, "archived": "false"}
    if obj != "companies":
        params["associations"] = "companies"

    def fetch(cursor: str | None, page: int) -> tuple[list[Any], str | None]:
        where = f"hubspot {obj} page {page}"
        body = crm.get_json(client, operation, path, params | ({"after": cursor} if cursor else {}), where)
        results = body.get("results") if isinstance(body, dict) else None
        if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
            raise crm.ImportFailed("no_records_list", f"{where}: reply has no results list")
        return results, crm.text(crm.dig(body, "paging", "next", "after"))

    return list(crm.pages(fetch, f"hubspot {obj}", max_pages))


def pull(token: str, *, transport: Transport, audit: guard.AuditSink, monitor: Monitor, base_url: str = BASE_URL,
         sleep: Callable[[float], None] = time.sleep, max_pages: int = crm.MAX_PAGES) -> crm.Import:  # fmt: skip
    ops = {op: path for op, (path, _) in OBJECTS.items()}
    client = crm.read_only_client("hubspot", base_url, ops, token, transport=transport, audit=audit, monitor=monitor,
                                  sleep=sleep)  # fmt: skip
    imp = crm.Import("hubspot")
    for r in _list(client, "list_companies", max_pages):
        p = crm.obj(r.get("properties"))
        crm.add_account(imp, r.get("id"), name=p.get("name"), website=p.get("domain"), industry=p.get("industry"),
                        employees=p.get("numberofemployees"), region=p.get("country"),
                        owner=p.get("hubspot_owner_id"))  # fmt: skip
    for r in _list(client, "list_contacts", max_pages):
        p = crm.obj(r.get("properties"))
        # A contact's primary company is its own property; the association list is the fallback.
        account = crm.text(p.get("associatedcompanyid")) or _company(r, "contact_to_company")
        crm.add_contact(imp, r.get("id"), account=account, email=p.get("email"), role=p.get("jobtitle"))
    for r in _list(client, "list_deals", max_pages):
        p = crm.obj(r.get("properties"))
        crm.add_deal(imp, r.get("id"), account=_company(r, "deal_to_company"), stage=p.get("dealstage"),
                     amount=p.get("amount"), created=p.get("createdate"), closed=p.get("closedate"),
                     is_closed=p.get("hs_is_closed"), is_won=p.get("hs_is_closed_won"),
                     loss_reason=p.get("closed_lost_reason"))  # fmt: skip
    return imp
