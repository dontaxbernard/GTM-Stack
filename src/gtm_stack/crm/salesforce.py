"""Salesforce, read-only: Accounts, Contacts and Opportunities through the REST query API (SOQL).

Auth is an OAuth access token for a user who can read those objects, sent as `Authorization: Bearer`, against
the org's own instance URL (`https://<org>.my.salesforce.com`). The three queries are constants, never built
from input.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import Client, Monitor, Transport

API = "/services/data/v61.0/query"
QUERIES = {
    "accounts": "SELECT Id, Name, Website, Industry, NumberOfEmployees, BillingCountry, OwnerId FROM Account",
    "contacts": "SELECT Id, AccountId, Email, Title FROM Contact",
    "opportunities": "SELECT Id, AccountId, StageName, Amount, CreatedDate, CloseDate, IsClosed, IsWon "
                     "FROM Opportunity",
}  # fmt: skip


HOSTS = (".salesforce.com", ".force.com")  # where an org's instance URL can live


def _query(client: Client, obj: str, max_pages: int) -> list[Mapping[str, Any]]:
    total: list[Any] = []

    def fetch(cursor: str | None, page: int) -> tuple[list[Any], str | None]:
        where = f"salesforce {obj} page {page}"
        # The first page sends the query; later pages follow `nextRecordsUrl`, a path under the same query URL.
        path, params = (API, {"q": QUERIES[obj]}) if cursor is None else (cursor, None)
        body = crm.get_json(client, "query", path, params, where)
        records = body.get("records") if isinstance(body, dict) else None
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise crm.ImportFailed("no_records_list", f"{where}: reply has no records list")
        if page == 1:
            total.append(body.get("totalSize"))
        nxt = None if body.get("done") is True else crm.text(body.get("nextRecordsUrl"))
        if nxt is not None and not nxt.startswith(API + "/"):
            raise crm.ImportFailed("bad_next_page", f"{where}: next-page link is not a query page")
        return records, nxt

    records = list(crm.pages(fetch, f"salesforce {obj}", max_pages))
    # Salesforce says how many records the query matched: a page lost on the way fails here, not silently.
    if isinstance(total[0], int) and total[0] != len(records):
        raise crm.ImportFailed("count_mismatch",
                               f"salesforce {obj}: got {len(records)} records, the query matched {total[0]}")
    return records


def pull(instance_url: str, token: str, *, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
         sleep: Callable[[float], None] = time.sleep, max_pages: int = crm.MAX_PAGES) -> crm.Import:  # fmt: skip
    parts = urlsplit(instance_url.strip())
    # The token goes wherever this URL points, so it must be a bare https Salesforce host: no path, port or login.
    host = parts.hostname or ""
    if (parts.scheme != "https" or not host.endswith(HOSTS) or parts.netloc.lower() != host or parts.path.strip("/")
            or parts.query):
        raise crm.ImportFailed("bad_instance_url", "salesforce: the instance URL must be https://<org>.my.salesforce.com")
    client = crm.read_only_client("salesforce", f"https://{host}", {"query": API}, token,
                                  transport=transport, audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    imp = crm.Import("salesforce")
    for r in _query(client, "accounts", max_pages):
        crm.add_account(imp, r.get("Id"), name=r.get("Name"), website=r.get("Website"), industry=r.get("Industry"),
                        employees=r.get("NumberOfEmployees"), region=r.get("BillingCountry"),
                        owner=r.get("OwnerId"))  # fmt: skip
    for r in _query(client, "contacts", max_pages):
        crm.add_contact(imp, r.get("Id"), account=r.get("AccountId"), email=r.get("Email"), role=r.get("Title"))
    for r in _query(client, "opportunities", max_pages):
        # shortcut: Salesforce has no standard loss-reason field; map the company's custom one in the mapping PR.
        crm.add_deal(imp, r.get("Id"), account=r.get("AccountId"), stage=r.get("StageName"), amount=r.get("Amount"),
                     created=r.get("CreatedDate"), closed=r.get("CloseDate"), is_closed=r.get("IsClosed"),
                     is_won=r.get("IsWon"), loss_reason=None)  # fmt: skip
    return imp
