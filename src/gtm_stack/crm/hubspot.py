"""HubSpot, read-only: companies, contacts and deals.

A full pull pages through the CRM v3 list API, 100 a page. An incremental pull (`since`) asks the search API for
records modified since then, oldest first, 200 a page; search returns no associations, so each page's companies
are read from the v4 associations API. Search and the associations read are POSTs that change nothing: the policy
declares exactly those paths as reads taken as POST, and nothing else.

Auth is a service key (or a legacy private-app token) with the `crm.objects.companies.read`,
`crm.objects.contacts.read` and `crm.objects.deals.read` scopes (sent as `Authorization: Bearer`).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import CallFailed, Client, Monitor, Transport
from gtm_stack.crm import mapping as fieldmap

BASE_URL = "https://api.hubapi.com"
OBJECTS = ("companies", "contacts", "deals")
TABLE = {"companies": "accounts", "contacts": "contacts", "deals": "opportunities"}
MODIFIED = {"companies": "hs_lastmodifieddate", "contacts": "lastmodifieddate", "deals": "hs_lastmodifieddate"}
# Read whatever the mapping says; these too, because the row needs them whatever the mapping.
FIXED = {"companies": ["hs_lastmodifieddate"],
         "contacts": ["associatedcompanyid", "lastmodifieddate", "createdate", "lifecyclestage", "num_associated_deals",
                      "hs_email_optout"],
         "deals": ["createdate", "closedate", "hs_is_closed", "hs_is_closed_won", "hs_lastmodifieddate"]}  # fmt: skip
PRIMARY = {"contacts": 1, "deals": 5}  # HubSpot's association type id for a record's primary company
SEARCH_LIMIT = 200
OPTED_OUT = "hs_email_optout"  # the contact unsubscribed from all email in HubSpot
OPERATIONS = {
    **{f"list_{o}": f"/crm/v3/objects/{o}" for o in OBJECTS},
    **{f"search_{o}": f"/crm/v3/objects/{o}/search" for o in OBJECTS},
    **{f"links_{o}": f"/crm/v4/associations/{o}/companies/batch/read" for o in ("contacts", "deals")},
}
OWNERS = "/crm/v3/owners"  # asked only for the names on a list a person works through
POST_READS = frozenset(op for op in OPERATIONS if not op.startswith("list_"))


def _company(record: Mapping[str, Any], primary: str) -> str | None:
    """From a list reply: the primary associated company (association type `primary`), else the lowest company id,
    else None. HubSpot can list one company twice (primary and unlabeled) in no documented order."""
    links = crm.dig(record, "associations", "companies", "results")
    links = [x for x in links if crm.text(crm.dig(x, "id"))] if isinstance(links, list) else []
    best = [x for x in links if crm.dig(x, "type") == primary] or links
    return _lowest(str(crm.dig(x, "id")) for x in best)


def company_of(record: Mapping[str, Any], obj: str) -> str | None:
    """The company a listed contact or deal is at."""
    return _company(record, "contact_to_company" if obj == "contacts" else "deal_to_company")


def _lowest(ids: Any) -> str | None:
    found = sorted({i.strip() for i in ids if i and i.strip()}, key=lambda i: (len(i), i))  # numeric order
    return found[0] if found else None


def _ms(value: Any) -> int | None:
    """Epoch milliseconds from an ISO-8601 time, keeping HubSpot's milliseconds (search filters take them)."""
    if crm.timestamp(value) is None:
        return None
    t = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    return round((t if t.tzinfo else t.replace(tzinfo=UTC)).timestamp() * 1000)


def _list(client: Client, obj: str, properties: list[str], max_pages: int) -> Iterator[dict[str, Any]]:
    params = {"limit": "100", "properties": ",".join(properties), "archived": "false"}
    if obj != "companies":
        params["associations"] = "companies"

    def fetch(cursor: str | None, page: int) -> tuple[list[Any], str | None]:
        where = f"hubspot {obj} page {page}"
        body = crm.get_json(client, f"list_{obj}", OPERATIONS[f"list_{obj}"],
                            params | ({"after": cursor} if cursor else {}), where)  # fmt: skip
        results = _results(body, where)
        for r in results:
            if obj != "companies":
                r["_company"] = company_of(r, obj)
        return results, crm.text(crm.dig(body, "paging", "next", "after"))

    return crm.pages(fetch, f"hubspot {obj}", max_pages)


def _search(client: Client, obj: str, properties: list[str], since: str, max_pages: int) -> Iterator[dict[str, Any]]:
    """Records modified at or after `since`, oldest first, by keyset paging; search's own `after` is never used.
    It pages by offset over a live order (an edit mid-run shifts the rest, so one record is skipped) and stops at
    10,000 results. Each page instead asks again from the last modified time read (`GTE`; records at that exact
    millisecond are read again and counted as `duplicate_id`). A page that ends inside one millisecond goes on
    with that millisecond's records by id (`EQ` time and `hs_object_id GT` the last id), so any number of records
    stamped at once (a Clay bulk write) is read in full."""
    prop = MODIFIED[obj]
    start = _ms(since)
    if start is None:
        raise crm.ImportFailed("bad_sync_time", f"hubspot {obj}: the sync start time is unreadable")

    def fetch(cursor: str | None, page: int) -> tuple[list[Any], str | None]:
        where = f"hubspot {obj} page {page}"
        # cursor: "<ms>:" reads modified >= ms; "<ms>=<id>" reads modified == ms with id > id
        tied = cursor is not None and "=" in cursor
        window, _, last_id = (cursor or f"{start}:").rstrip(":").partition("=")
        if tied:
            filters = [{"propertyName": prop, "operator": "EQ", "value": window},
                       {"propertyName": "hs_object_id", "operator": "GT", "value": last_id}]  # fmt: skip
            sort = "hs_object_id"
        else:
            filters, sort = [{"propertyName": prop, "operator": "GTE", "value": window}], prop
        body = {"filterGroups": [{"filters": filters}], "sorts": [{"propertyName": sort, "direction": "ASCENDING"}],
                "properties": properties, "limit": SEARCH_LIMIT}  # fmt: skip
        reply = crm.get_json(client, f"search_{obj}", OPERATIONS[f"search_{obj}"], None, where, body=body)
        results = _results(reply, where)
        if obj != "companies":
            _link(client, obj, results, where)
        more = crm.text(crm.dig(reply, "paging", "next", "after")) is not None
        if tied:  # this millisecond's records, by id; when they run out, go on after it
            ident = crm.text(results[-1].get("id")) if results else None
            return results, (f"{window}={ident}" if more and ident else f"{int(window) + 1}:")
        if not more:
            return results, None
        last = _ms(crm.obj(results[-1].get("properties")).get(prop)) if results else None
        if last is not None and last > int(window):
            return results, f"{last}:"
        if last is None:
            raise crm.ImportFailed("no_records_list", f"{where}: a result has no readable {prop}")
        return results, f"{window}=0"

    return crm.pages(fetch, f"hubspot {obj}", max_pages)


def _link(client: Client, obj: str, results: list[dict[str, Any]], where: str) -> None:
    """Set `_company` on each search result from the v4 associations API: the primary company, else the lowest id.
    A contact whose own `associatedcompanyid` is set needs no lookup."""
    own = "associatedcompanyid" if obj == "contacts" else ""
    need = [str(r.get("id")) for r in results
            if crm.text(r.get("id")) and not (own and crm.text(crm.dig(r, "properties", own)))]
    links: dict[str, str | None] = {}
    if need:
        reply = crm.get_json(client, f"links_{obj}", OPERATIONS[f"links_{obj}"], None, f"{where} companies",
                             body={"inputs": [{"id": i} for i in need]})  # fmt: skip
        for item in reply.get("results", []) if isinstance(reply, dict) else []:
            to = [t for t in crm.dig(item, "to") or [] if isinstance(t, dict)] if isinstance(item, dict) else []
            primary = [t for t in to if any(isinstance(a, dict) and (a.get("typeId") == PRIMARY[obj]
                                                                    or a.get("label") == "Primary")
                                            for a in t.get("associationTypes") or [])]  # fmt: skip
            links[str(crm.dig(item, "from", "id"))] = _lowest(str(t.get("toObjectId")) for t in primary or to)
    for r in results:
        r["_company"] = links.get(str(r.get("id")))


def _results(body: Any, where: str) -> list[dict[str, Any]]:
    results = body.get("results") if isinstance(body, dict) else None
    if not isinstance(results, list) or not all(isinstance(r, dict) for r in results):
        raise crm.ImportFailed("no_records_list", f"{where}: reply has no results list")
    return results


def recipients(token: str, ids: Sequence[str], *, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
               mapping: fieldmap.Mapping_ | None = None, people: bool = False,
               sleep: Callable[[float], None] = time.sleep) -> dict[str, crm.Recipient]:  # fmt: skip
    """These contacts' current addresses and email opt-outs, one read each. A contact that is gone, or has no
    address, is left out. An opt-out that can't be read is an error, never a no. `people`: their names, phone numbers
    and "do not call" too, and those without an address."""
    # shortcut: one call per contact, fine for a day's sending limit (50 by default) and a few hundred customers to win
    # back (about 10 a second); batch/read, a POST, past a few thousand.
    client = crm.read_only_client("hubspot", BASE_URL, {"list_contacts": OPERATIONS["list_contacts"]}, token,
                                  transport=transport, audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    m = mapping or fieldmap.default("hubspot")
    more = ["firstname", "lastname", *m.fields["lead_phone"], *m.fields["do_not_call"]] if people else []
    params = {"properties": ",".join([*m.fields["email"], OPTED_OUT, *more]), "archived": "false"}
    out = {}
    for i in ids:
        if not re.fullmatch(r"[A-Za-z0-9]{1,32}", i):  # it joins the URL's path
            raise crm.ImportFailed("bad_id", "hubspot: a contact id is not letters and digits")
        try:
            reply = client.call("list_contacts", "GET", f"{OPERATIONS['list_contacts']}/{i}", params=params).json()
        except CallFailed as err:
            if err.status == 404:
                continue
            raise crm.refusal(err, "hubspot contacts") from None
        except ValueError:
            raise crm.ImportFailed("not_json", "hubspot contacts: reply is not JSON") from None
        p = crm.obj(crm.dig(reply, "properties"))
        if (address := crm.text(m.pick(p, "email"))) is None and not people:
            continue
        # HubSpot sends null for a contact that never opted out, and leaves out a property the key can't read.
        opted_out = str(p.get(OPTED_OUT, "missing") or "false").strip().lower()
        if opted_out not in ("true", "false"):
            raise crm.ImportFailed("no_opt_out", f"hubspot contacts: a reply has no readable {OPTED_OUT}")
        first, last = crm.text(p.get("firstname")) or "", crm.text(p.get("lastname")) or ""
        out[i] = crm.Recipient(address or "", opted_out == "true", f"{first} {last}".strip(), first,
                               crm.text(m.pick(p, "lead_phone")) or "", m.said_no(p, "do_not_call"))  # fmt: skip
    return out


def owners(token: str, ids: Iterable[str], *, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
           sleep: Callable[[float], None] = time.sleep) -> dict[str, str]:  # fmt: skip
    """The names of the people who own records, by their number in HubSpot; one that is gone or has no name is left out.
    It needs the `crm.objects.owners.read` scope, which nothing else here does."""
    client = crm.read_only_client("hubspot", BASE_URL, {"owner": OWNERS}, token, transport=transport, audit=audit,
                                  monitor=monitor, sleep=sleep)  # fmt: skip
    out = {}
    for i in ids:
        if not re.fullmatch(r"[0-9]{1,32}", i):  # it joins the URL's path
            continue
        try:
            who = client.call("owner", "GET", f"{OWNERS}/{i}").json()
        except CallFailed as err:
            if err.status == 404:
                continue
            raise crm.refusal(err, "hubspot owners") from None
        except ValueError:
            raise crm.ImportFailed("not_json", "hubspot owners: reply is not JSON") from None
        if name := " ".join(filter(None, (crm.text(crm.dig(who, k)) for k in ("firstName", "lastName")))):
            out[i] = name
    return out


def pull(token: str, *, transport: Transport, audit: guard.AuditSink, monitor: Monitor, base_url: str = BASE_URL,
         sleep: Callable[[float], None] = time.sleep, max_pages: int = crm.MAX_PAGES,
         mapping: fieldmap.Mapping_ | None = None, since: Mapping[str, str] | None = None,
         sink: Callable[[crm.Import], None] | None = None, flush_every: int = 5_000) -> crm.Import:  # fmt: skip
    """Every record (`since` None), or those modified since each table's time in `since` (an incremental sync;
    a table missing from `since` is read whole)."""
    client = crm.read_only_client("hubspot", base_url, OPERATIONS, token, transport=transport, audit=audit,
                                  monitor=monitor, sleep=sleep)  # fmt: skip
    imp = crm.Import("hubspot", mapping, sink, flush_every)
    m = imp.fields
    imp.no_calls_read = bool(m.fields["do_not_call"])  # HubSpot has no standard field for it
    for obj in OBJECTS:
        mapped = m.properties(TABLE[obj]) + (m.properties("leads") if obj == "contacts" else [])
        props = list(dict.fromkeys([*mapped, *FIXED[obj]]))
        start = (since or {}).get(TABLE[obj])
        records = _list(client, obj, props, max_pages) if start is None else _search(client, obj, props, start,
                                                                                         max_pages)  # fmt: skip
        for r in records:
            p = crm.obj(r.get("properties"))
            imp.saw(TABLE[obj], p.get(MODIFIED[obj]))
            if obj == "companies":
                crm.add_account(imp, r.get("id"), name=m.pick(p, "name"), website=m.pick(p, "domain"),
                                industry=m.pick(p, "industry"), employees=m.pick(p, "employees"),
                                region=m.pick(p, "region"), owner=m.pick(p, "owner"), signals=m.signals(p),
                                unproven_kinds=crm.unchecked(m, p), activity=m.pick(p, "company_activity"))  # fmt: skip
            elif obj == "contacts":
                # A contact's primary company is its own property; the association is the fallback.
                account, email, role = (crm.text(p.get("associatedcompanyid")) or r.get("_company"),
                                        m.pick(p, "email"), m.pick(p, "role"))  # fmt: skip
                crm.add_contact(imp, r.get("id"), account=account, email=email, role=role,
                                verified=m.pick(p, "verified_at"))  # fmt: skip
                crm.add_lead(imp, r.get("id"), account=account, email=email, role=role,
                             phones=[p.get(f) for f in m.fields["lead_phone"]], created=p.get("createdate"),
                             status=m.pick(p, "lead_status"), owner=m.pick(p, "lead_owner"),
                             activity=m.pick(p, "lead_activity"), next_activity=m.pick(p, "lead_next"),
                             do_not_call=m.said_no(p, "do_not_call"),
                             email_opt_out=crm.refused(p.get(OPTED_OUT)),
                             moved_on=str(p.get("lifecyclestage")).lower() in crm.PAST_LEAD
                             or (crm.whole(p.get("num_associated_deals")) or 0) > 0)  # fmt: skip
            else:
                crm.add_deal(imp, r.get("id"), account=r.get("_company"), stage=m.pick(p, "stage"),
                             amount=m.pick(p, "amount"), created=p.get("createdate"), closed=p.get("closedate"),
                             is_closed=p.get("hs_is_closed"), is_won=p.get("hs_is_closed_won"),
                             loss_reason=m.pick(p, "loss_reason"), owner=m.pick(p, "deal_owner"),
                             activity=m.pick(p, "deal_activity"), next_activity=m.pick(p, "deal_next"),
                             currency=m.pick(p, "currency"))  # fmt: skip
    return imp
