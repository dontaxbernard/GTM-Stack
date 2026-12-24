"""HubSpot write-back: batch read and batch update of companies, contacts and deals (CRM v3), 100 records a call.

The key needs, per object written, `crm.objects.<obj>.read` and `.write` and `crm.schemas.<obj>.read`, and
`crm.objects.owners.read` when an owner is written. Batch reads are POSTs that change nothing (declared POST reads);
batch create, batch update and the merges are the only writes, and the guard asks a person for each call.

A cleanup (`crm_writeback.cleanup`) also reads whole companies, contacts and deals and what is linked to them, and
merges two of a kind. The merge call is HubSpot's dated API, because the v3 one is deprecated. Until March 1, 2027 the
merged record gets a new record id unless the account opted in early; after that it keeps the primary's. Both are
handled: the id is read from the answer.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Client
from gtm_stack.crm import hubspot as reader
from gtm_stack.crm_writeback import cleanup, load

NAME = "hubspot"
OBJECT = {"accounts": "companies", "contacts": "contacts", "opportunities": "deals"}
RECORD = cleanup.RECORD
# A field every account has on each kind: a list of fields without it is not the whole list.
NAMED_BY = {"accounts": "name", "contacts": "lastname", "opportunities": "dealname"}
DIGITS = re.compile(r"\d{1,20}")
# What most records are linked to. For companies, each kind is read for many in one call, its own declared read.
LINKS = ("contacts", "deals", "tickets", "companies", "notes", "calls", "emails", "meetings", "tasks")
# What some accounts link to a record too, and the account's own custom objects. A kind the account or the key doesn't
# have is left out, and the last question names it.
# shortcut: one call per record and kind (and all of LINKS so, for contacts and deals), up to 200 records a run; batch
# these when a customer's plan takes more than a few minutes.
MORE_LINKS = ("line_items", "quotes", "invoices", "orders", "carts", "subscriptions", "commerce_payments", "leads",
              "communications", "postal_mail", "appointments", "courses", "listings", "services", "projects")
OBJECT_TYPE = re.compile(r"\d{1,4}-\d{1,20}")
MERGE_SECONDS = 60.0  # a big record takes HubSpot a while, and a merge is never sent twice
NO_LINKS = "NO_ASSOCIATIONS_FOUND"  # how HubSpot says a record has none of a kind: an error, beside the others' results
MAX_LINK_PAGES = 200
MERGE = {"accounts": "/crm/objects/2026-09/companies/merge", "contacts": "/crm/objects/2026-09/contacts/merge",
         "opportunities": "/crm/objects/2026-09/0-3/merge"}  # fmt: skip
REFUSED = {400, 401, 403, 404, 405, 410, 422}  # a clear no; anything else may be a passing error, and stops the plan
SNAPSHOT_BATCH = 50
# The field that ties a record to its Salesforce one: HubSpot stops syncing the record merged away.
SYNCED = "salesforceaccountid"
TIES = (SYNCED, "salesforcecontactid", "salesforceleadid", "salesforceopportunityid", "hs_salesforceopportunityid")
# https://knowledge.hubspot.com/records/merge-records
OLDER = "the older source, unless one was set by hand"
OLDEST = "the oldest date"
NEW_ID = "HubSpot may give the merged record a new id, and both old ids still lead to it"
ID_TOLD = ("HubSpot may give each merged record a new id. Both old ids still lead to it in HubSpot, but a file or tool "
           "that keeps HubSpot ids still holds the old ones. A person's main company may show its new id "
           "too.")  # fmt: skip
FURTHEST = "the stage furthest along"
ADD = {"accounts": "/crm/objects/2026-09/companies/batch/create",
       "contacts": "/crm/objects/2026-09/contacts/batch/create",
       "opportunities": "/crm/objects/2026-09/0-3/batch/create"}  # fmt: skip
MAX_LISTED = 10_000  # pages of 100 records: a million of one kind
KIND = {"string": "text", "number": "number", "bool": "bool", "enumeration": "option",
        "date": "date", "datetime": "date"}


class HubSpot:
    crm = NAME
    batch = 100
    owner_fields = frozenset({"hubspot_owner_id"})
    merge_seconds: float = MERGE_SECONDS
    adds: Mapping[str, str] = {
        "accounts": "create_companies", "contacts": "create_contacts", "opportunities": "create_deals"}
    merges: Mapping[str, str] = {
        "accounts": "merge_companies", "contacts": "merge_contacts", "opportunities": "merge_deals"}
    behind: re.Pattern[str] = re.compile("(?!)")  # none: each kind this key can't read is one a business uses
    also_lost: Mapping[str, tuple[str, ...]] = {
        "accounts": ("A contact whose main company was the other one loses that mark.", ID_TOLD),
        "contacts": ("Both email addresses stay on the person, the other one as a second address. The other record "
                    "leaves its static lists and its workflows, and the one that stays may leave its workflows too.",
                    ID_TOLD),
        "opportunities": ("Two deals become one, so their amounts are no longer added up in your reports. The other "
                         "record leaves its static lists and its workflows.",
                         "HubSpot counts a merged deal as entering its stage on the day of the merge, so reports on "
                         "time in a stage start over for it. The old dates stay in the before file.",
                         ID_TOLD)}  # fmt: skip
    # Where the kept record's value doesn't simply win.
    decides: Mapping[str, Mapping[str, str]] = {
        "accounts": {"hs_object_id": NEW_ID, "createdate": OLDEST, "lifecyclestage": FURTHEST,
                     "hs_additional_domains": "the domains of both", "hs_analytics_source": OLDER},
        "contacts": {"hs_object_id": NEW_ID, "createdate": OLDEST, "lifecyclestage": FURTHEST,
                     "hs_analytics_source": OLDER, "hs_additional_emails": "the addresses of both",
                     "hs_marketable_status": "the one that may be marketed to most",
                     "hs_legal_basis": "the most recent"},
        "opportunities": {"hs_object_id": NEW_ID, "createdate": OLDEST}}  # fmt: skip

    def valid_id(self, rid: str) -> bool:
        return bool(DIGITS.fullmatch(rid))

    def account(self, client: Client, settings: Mapping[str, str]) -> str:
        """The portal id: a run is applied and undone only on the portal it read."""
        portal = crm.dig(wb.reply(client.call("account", "GET", "/account-info/v3/details")), "portalId")
        if isinstance(portal, bool) or not DIGITS.fullmatch(str(portal)):
            raise wb.WritebackError("hubspot: the account details gave no portal id")
        return str(portal)

    def schema(self, client: Client, obj: str, names: Sequence[str]) -> dict[str, wb.Field]:
        out = {}
        for name in names:
            try:
                p = wb.reply(client.call("properties", "GET", f"/crm/v3/properties/{OBJECT[obj]}/{name}"))
            except CallFailed as err:
                if err.status == 404:
                    continue  # absent: check_schema names it
                raise
            if not isinstance(p, dict):
                raise wb.WritebackError(f"hubspot: the field {name} could not be read")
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
        path = f"/crm/v3/objects/{OBJECT[obj]}/batch/read"
        results = crm.dig(wb.reply(client.call(f"read_{OBJECT[obj]}", "POST", path, body=body)), "results")
        if not isinstance(results, list):  # else every record would look deleted
            raise wb.WritebackError(f"hubspot: the {OBJECT[obj]} could not be read")
        out = {}
        for r in results:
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
                reply = wb.reply(client.call("owners", "GET", f"/crm/v3/owners/{owner}"))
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

    # --- cleanup: whole records, and merging two (`cleanup.Merger`) ---

    def fields(self, client: Client, obj: str) -> dict[str, bool]:
        out: dict[str, bool] = {}
        for kind in (None, "sensitive", "highly_sensitive"):  # HubSpot leaves sensitive fields out unless asked
            reply = wb.reply(client.call("properties", "GET", f"/crm/v3/properties/{OBJECT[obj]}",
                                         params={"dataSensitivity": kind} if kind else None))  # fmt: skip
            if not isinstance(found := crm.dig(reply, "results"), list):
                raise wb.WritebackError(f"hubspot: the list of {RECORD[obj]} fields could not be read")
            out |= {str(p["name"]): not (p.get("calculated") is True
                                         or crm.dig(p, "modificationMetadata", "readOnlyValue") is True)
                    for p in found if isinstance(p, dict) and crm.text(p.get("name"))}  # fmt: skip
        if NAMED_BY[obj] not in out:
            raise wb.WritebackError(f"hubspot: the list of {RECORD[obj]} fields could not be read")
        return out

    def rules(self, client: Client, obj: str) -> dict[str, list[Any]]:
        return {}  # HubSpot fills the kept record's empty fields by its own rules

    def kinds(self, client: Client, obj: str, rid: str) -> tuple[list[str], list[str]]:
        """What else a record can be linked to in this account, and what this key can't read, tried on one record."""
        more, unread = list(MORE_LINKS), []
        try:
            found = crm.dig(wb.reply(client.call("schemas", "GET", "/crm/v3/schemas", may_refuse=REFUSED)), "results")
            if not isinstance(found, list):
                raise wb.WritebackError("hubspot: the list of custom objects could not be read")
            more += [i for s in found if OBJECT_TYPE.fullmatch(i := str(crm.dig(s, "objectTypeId")))]
        except CallFailed as err:
            if err.status not in REFUSED:
                raise
            unread.append("custom objects")
        readable = []
        for kind in more:
            try:
                self._linked(client, obj, kind, rid, may_refuse=REFUSED)
                readable.append(kind)
            except CallFailed as err:
                if err.status not in REFUSED:
                    raise
                unread.append(kind)  # whatever the reason, the approver is told
        return readable, unread

    def snapshot(self, client: Client, obj: str, rids: Sequence[str], names: Sequence[str],
                 more: Sequence[str] = ()) -> dict[str, cleanup.Snapshot]:  # fmt: skip
        out: dict[str, cleanup.Snapshot] = {}
        for i in range(0, len(rids), SNAPSHOT_BATCH):
            some = rids[i:i + SNAPSHOT_BATCH]
            values = self.read(client, obj, some, names)
            links = [self._links(client, kind, sorted(values)) if obj == "accounts" else
                     {rid: self._linked(client, obj, kind, rid) for rid in values} for kind in LINKS] if values else []
            for rid, found in values.items():
                kept = {n: str(v) for n, v in found.items() if v is not None and v != ""}
                ids = {k: v for by_id in links for k, v in by_id[rid].items()}
                for kind in more:
                    ids |= self._linked(client, obj, kind, rid)
                out[rid] = cleanup.Snapshot(kept, {k: cleanup.in_order(v) for k, v in ids.items()})
        return out

    def _linked(self, client: Client, obj: str, kind: str, rid: str,
                may_refuse: Collection[int] = ()) -> dict[str, set[str]]:  # fmt: skip
        """What one record is linked to, of one kind, all pages: like `_links`, for what has no batch read."""
        out: dict[str, set[str]] = {}
        params = {"limit": "500"}
        for _ in range(MAX_LINK_PAGES):
            reply = wb.reply(client.call(f"linked_{OBJECT[obj]}", "GET",
                                         f"/crm/v4/objects/{OBJECT[obj]}/{rid}/associations/{kind}",
                                         params=params, may_refuse=may_refuse))  # fmt: skip
            _add(out, kind, crm.dig(reply, "results"), RECORD[obj])
            if not (after := crm.text(crm.dig(reply, "paging", "next", "after"))):
                return out
            params = {**params, "after": after}
        raise wb.WritebackError(f"hubspot: the {kind} linked to a {RECORD[obj]} could not be read in full")

    def _links(self, client: Client, kind: str, rids: Sequence[str]) -> dict[str, dict[str, set[str]]]:
        """The ids of every `kind` linked to each company, all pages, and again under each label they carry. Anything
        but a clear answer is an error: a list that came back short would be saved as if it were whole."""
        found: dict[str, dict[str, set[str]]] = {r: {} for r in rids}
        ask: list[dict[str, str]] = [{"id": r} for r in rids]
        clear, told = set[str](), 0
        path = f"/crm/v4/associations/companies/{kind}/batch/read"
        for _ in range(MAX_LINK_PAGES):
            reply = wb.reply(client.call(f"links_{kind}", "POST", path, body={"inputs": ask}))
            results = crm.dig(reply, "results")
            if not isinstance(results, list) or any(not str(crm.dig(e, "subCategory")).endswith(NO_LINKS)
                                                    for e in crm.dig(reply, "errors") or []):  # fmt: skip
                break
            ask, told = [], told + len(crm.dig(reply, "errors") or [])
            for r in results:
                rid = str(crm.dig(r, "from", "id"))
                clear.add(rid)
                _add(found.get(rid), kind, crm.dig(r, "to"), "company")
                if after := crm.text(crm.dig(r, "paging", "next", "after")):
                    ask.append({"id": rid, "after": after})
            if not ask:
                left = [r for r in rids if r not in clear]
                for rid in left if len(left) > told else ():  # left out without a word: ask for each by itself
                    found[rid] = self._linked(client, "accounts", kind, rid)
                return found
        raise wb.WritebackError(f"hubspot: the {kind} linked to a company could not be read in full")

    def refuses(self, client: Client, obj: str) -> Callable[[cleanup.Snapshot, cleanup.Snapshot], str | None]:
        def why(keep: cleanup.Snapshot, merge: cleanup.Snapshot) -> str | None:
            if any(merge.values.get(n) for n in TIES):
                return "the record merged away syncs with Salesforce, and a merge would stop that"
            if keep.links.get("line_items") and merge.links.get("line_items"):
                return ("both have products listed (line items), and one deal with both lists would count them twice: "
                        "remove one list in HubSpot first")  # fmt: skip
            return None

        return why

    def merge(self, client: Client, obj: str, keep: str, merge: str, fill: Mapping[str, str]) -> str:
        try:  # HubSpot fills the kept record's empty fields itself
            reply = client.call(self.merges[obj], "POST", MERGE[obj],
                                body={"primaryObjectId": keep, "objectIdToMerge": merge}).json()  # fmt: skip
        except ValueError:
            raise wb.Unknown() from None
        result = str(crm.dig(reply, "id"))
        if not DIGITS.fullmatch(result):
            raise wb.Unknown()
        return result

    def check_links(self, client: Client, obj: str) -> None:
        """For the connection test: the key can read everything a merge needs, on the first record there is."""
        first = crm.dig(wb.reply(client.call(f"one_{OBJECT[obj]}", "GET", f"/crm/v3/objects/{OBJECT[obj]}",
                                             params={"limit": "1"})), "results")  # fmt: skip
        self.snapshot(client, obj, [str(crm.dig(c, "id")) for c in first or []], sorted(self.fields(client, obj)))

    # --- loading a file (`load.Loader`) ---

    def everyone(self, client: Client, obj: str, names: Sequence[str]) -> dict[str, load.Record]:
        kind = OBJECT[obj]
        params = {"limit": "100", "properties": ",".join(names), "archived": "false"}
        if obj != "accounts":
            params["associations"] = "companies"

        def fetch(cursor: str | None, page: int) -> tuple[list[Any], str | None]:
            reply = wb.reply(client.call(f"one_{kind}", "GET", f"/crm/v3/objects/{kind}",
                                         params=params | ({"after": cursor} if cursor else {})))  # fmt: skip
            some = crm.dig(reply, "results")
            if not isinstance(some, list) or not all(DIGITS.fullmatch(str(crm.dig(r, "id"))) for r in some):
                raise wb.WritebackError(f"hubspot: the list of {kind} could not be read")
            return some, crm.text(crm.dig(reply, "paging", "next", "after"))

        out = {}
        for r in crm.pages(fetch, f"hubspot {kind}", MAX_LISTED):
            values = crm.obj(crm.dig(r, "properties"))
            at = "" if obj == "accounts" else reader.company_of(r, kind) or ""
            out[str(r["id"])] = load.Record({n: str(v) for n in names if (v := values.get(n)) not in (None, "")}, at)
        return out

    def stages(self, client: Client) -> list[load.Stage]:
        found = crm.dig(wb.reply(client.call("pipelines", "GET", "/crm/v3/pipelines/deals")), "results")
        if not isinstance(found, list) or not found:
            raise wb.WritebackError("hubspot: the deal stages could not be read")
        out = []
        for p in found:
            for s in crm.dig(p, "stages") or []:
                data = crm.obj(crm.dig(s, "metadata"))
                closed = str(data.get("isClosed")).lower() == "true"
                won = closed and wb.number(data.get("probability")) == "1"
                out.append(load.Stage((str(crm.dig(s, "label")), str(crm.dig(s, "id"))), str(crm.dig(p, "label")),
                                      {"dealstage": str(crm.dig(s, "id")), "pipeline": str(crm.dig(p, "id"))},
                                      "won" if won else "lost" if closed else "open"))  # fmt: skip
        return out

    def create(self, client: Client, obj: str, rows: Sequence[load.New],
               fields: Mapping[str, wb.Field]) -> dict[str, load.Told]:  # fmt: skip
        """A trace id on each row makes HubSpot answer for each (207) when some fail. Its docs don't promise the id on
        a record that was added, so one without it is told by its name, website or address."""
        kind = OBJECT[obj]
        inputs = [{"objectWriteTraceId": x.item, "properties": dict(x.values), "associations": [
            {"to": {"id": x.company}, "types": [{"associationCategory": "HUBSPOT_DEFINED",
                                                 "associationTypeId": reader.PRIMARY[kind]}]}] if x.company else []}
                  for x in rows]  # fmt: skip
        try:
            reply = client.call(f"create_{kind}", "POST", ADD[obj], body={"inputs": inputs}).json()
        except ValueError:
            raise wb.Unknown() from None
        if not isinstance(reply, dict):
            raise wb.Unknown()
        sent, out = {x.item for x in rows}, dict[str, load.Told]()
        for e in reply.get("errors") or []:
            code = str(crm.dig(e, "category"))
            for item in crm.dig(e, "context", "objectWriteTraceId") or [] if isinstance(e, dict) else []:
                out[str(item)] = load.Told(None, code if wb.CODE.fullmatch(code) else "error")
        by_name: dict[tuple[str, ...], list[str]] = defaultdict(list)
        for x in rows:
            by_name[_named(x.values)].append(x.item)
        for r in reply.get("results") or []:
            rid, item = str(crm.dig(r, "id")), str(crm.dig(r, "objectWriteTraceId") or "")
            if item not in sent:
                same = by_name[_named(crm.obj(crm.dig(r, "properties")))]
                item = same[0] if len(same) == 1 else ""  # two alike stay unanswered, and are settled by reading
            if DIGITS.fullmatch(rid):
                out[item] = load.Told(rid)
        return {item: told for item, told in out.items() if item in sent}

    def now_at(self, client: Client, obj: str, rid: str) -> str | None:
        try:
            result = str(crm.dig(wb.reply(client.call(f"one_{OBJECT[obj]}", "GET",
                                                      f"/crm/v3/objects/{OBJECT[obj]}/{rid}")), "id"))  # fmt: skip
        except CallFailed as err:
            if err.status == 404:
                return None
            raise
        if not DIGITS.fullmatch(result):  # not a "gone": taking it for one would leave links out of the files
            raise wb.WritebackError(f"hubspot: whether a {RECORD[obj]} is still there could not be read")
        return result


def _add(found: dict[str, set[str]] | None, kind: str, to: Any, to_what: str) -> None:
    ids = [str(crm.dig(t, "toObjectId")) for t in to] if isinstance(to, list) else [""]
    if found is None or not all(DIGITS.fullmatch(i) for i in ids):
        raise wb.WritebackError(f"hubspot: the {kind} linked to a {to_what} could not be read")
    for t, i in zip(to, ids, strict=True):
        labels = [str(x) for a in crm.dig(t, "associationTypes") or [] if (x := crm.dig(a, "label"))]
        for k in (kind, *(f"{kind}{cleanup.LABELLED}{x}" for x in labels)):
            found.setdefault(k, set()).add(i)


def _named(values: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(values.get(n) or "").strip().casefold() for n in
                 ("name", "domain", "firstname", "lastname", "email", "dealname"))  # fmt: skip


ADAPTER = HubSpot()
wb.ADAPTERS[NAME] = ADAPTER
cleanup.MERGERS[NAME] = ADAPTER
load.LOADERS[NAME] = ADAPTER
ig.register(ig.Provider(
    "hubspot-write", "crm_write", "HubSpot write-back", "https://api.hubapi.com", ("token",),
    reads={"account": "/account-info/v3/details", "properties": "/crm/v3/properties/", "owners": "/crm/v3/owners/",
           "read_companies": "/crm/v3/objects/companies/batch/read",
           "read_contacts": "/crm/v3/objects/contacts/batch/read", "read_deals": "/crm/v3/objects/deals/batch/read",
           "schemas": "/crm/v3/schemas", "pipelines": "/crm/v3/pipelines/deals",
           "one_companies": "/crm/v3/objects/companies", "one_contacts": "/crm/v3/objects/contacts",
           "one_deals": "/crm/v3/objects/deals", "linked_companies": "/crm/v4/objects/companies",
           "linked_contacts": "/crm/v4/objects/contacts", "linked_deals": "/crm/v4/objects/deals",
           "links_contacts": "/crm/v4/associations/companies/contacts/batch/read",
           "links_deals": "/crm/v4/associations/companies/deals/batch/read",
           "links_tickets": "/crm/v4/associations/companies/tickets/batch/read",
           "links_companies": "/crm/v4/associations/companies/companies/batch/read",
           "links_notes": "/crm/v4/associations/companies/notes/batch/read",
           "links_calls": "/crm/v4/associations/companies/calls/batch/read",
           "links_emails": "/crm/v4/associations/companies/emails/batch/read",
           "links_meetings": "/crm/v4/associations/companies/meetings/batch/read",
           "links_tasks": "/crm/v4/associations/companies/tasks/batch/read"},
    writes={"update_companies": "/crm/v3/objects/companies/batch/update",
            "update_contacts": "/crm/v3/objects/contacts/batch/update",
            "update_deals": "/crm/v3/objects/deals/batch/update",
            "create_companies": "/crm/objects/2026-09/companies/batch/create",
            "create_contacts": "/crm/objects/2026-09/contacts/batch/create",
            "create_deals": "/crm/objects/2026-09/0-3/batch/create",
            "merge_companies": "/crm/objects/2026-09/companies/merge",
            "merge_contacts": "/crm/objects/2026-09/contacts/merge", "merge_deals": "/crm/objects/2026-09/0-3/merge"},
    post_reads=frozenset({"read_companies", "read_contacts", "read_deals", "links_contacts", "links_deals",
                          "links_tickets", "links_companies", "links_notes", "links_calls", "links_emails",
                          "links_meetings", "links_tasks"}),
    test=cleanup.tested(ADAPTER, ADAPTER.check_links), headers=lambda s: {"Authorization": f"Bearer {s['token']}"},
    settings=("fields", "max_records", "score_field", "owner_field", "max_merges", "merge_records", "max_adds",
              "approver"),
    check_settings=wb.check_settings(NAME),
))  # fmt: skip
