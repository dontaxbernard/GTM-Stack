"""Salesforce write-back: Accounts, Contacts and Opportunities through the sObject Collections API, 200 a call.

A cleanup (`crm_writeback.cleanup`) also reads whole accounts, contacts and leads and what is linked to
them, and merges two of a kind. It has no way to merge two opportunities, for anyone. Salesforce merges only through
its SOAP API (or its own Apex code), so that one call is XML:
https://developer.salesforce.com/docs/platform/api/guide/sforce-api-calls-merge.html

Needs a ready access token (secret `token`) for a user with edit access to the allow-listed fields, against the
org's My Domain host (setting `instance_url`). Current values are read with SOQL built only from field names that
passed the naming rules and record ids of exactly 18 letters and digits. Updates and new records are sent with
`allOrNone: false` so each record is answered on its own; the guard asks a person for each call.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import TOKEN_HERE, CallFailed, Client
from gtm_stack.crm import mapping
from gtm_stack.crm import salesforce as reader
from gtm_stack.crm_writeback import cleanup, load

NAME = "salesforce"
DATA = "/services/data/v61.0"
SOBJECT = reader.SOBJECT
A = {"accounts": "an account", "contacts": "a contact", "leads": "a lead"}
ID = re.compile(r"[A-Za-z0-9]{18}")
KIND = {"date": "date", "datetime": "date",
        "string": "text", "textarea": "text", "url": "text", "reference": "text", "picklist": "option",
        "boolean": "bool", "double": "number", "int": "number", "currency": "number", "percent": "number"}  # fmt: skip
CONTACT_TYPES = frozenset({"email", "phone", "address"})

NAMED = mapping.NAMES[NAME]
SOAP = "/services/Soap/u/61.0"
NOT_VALUES = frozenset({"address", "location", "base64", "id"})  # an address is read as its street, city and so on
UNREAD = "IsUnreadByOwner"  # seen live: a merge marks a lead as read, and so does its owner by opening it
# Kept by Salesforce about the record itself. Any other field this user may not edit holds the business's own data.
ITS_OWN = frozenset({
    "CreatedDate", "CreatedById", "LastModifiedDate", "LastModifiedById", "SystemModstamp", "LastActivityDate",
    "LastViewedDate", "LastReferencedDate", "PhotoUrl", "IsDeleted", "MasterRecordId", "JigsawCompanyId", "CleanStatus",
    "IsPersonAccount", "IsPartner", "IsCustomerPortal", "IsBuyer", "ActivityMetricId", "ActivityMetricRollupId",
    "ConnectionReceivedId", "ConnectionSentId", "IsPriorityRecord", "LastCURequestDate", "LastCUUpdateDate",
    "IsEmailBounced", "EmailBouncedReason", "EmailBouncedDate", "FirstCallDateTime", "FirstEmailDateTime",
    "IsConverted", UNREAD, "Name"})  # fmt: skip - a person's name is read as its first name, last name and so on
CHILDREN = "ChildAccounts"
PARENT = f"{cleanup.FAMILY}{cleanup.LABELLED}Parent Account"
SHARED = "AccountContactRelations"  # one contact at several accounts: Salesforce won't merge two that share one
AT = f"{SHARED}{cleanup.LABELLED}Contact"
# Rows that only tie a person to something, by what they are tied to and how. When both people are tied to one thing,
# Salesforce keeps one of the two rows, so the thing itself is what has to be there after a merge.
TIED = {SHARED: ("AccountId", "Roles"), "CampaignMembers": ("CampaignId", "Status"),
        "OpportunityContactRoles": ("OpportunityId", "Role"), "CaseContactRoles": ("CasesId", "Role"),
        "ContractContactRoles": ("ContractId", "Role"), "AccountContactRoles": ("AccountId", "Role")}  # fmt: skip
NO_DEALS = "Salesforce has no way to merge two deals, so we don't look for duplicate deals there"
LEAD = "00Q"  # how every Lead's id starts
USERS = "Users"  # who signs in to a portal as this contact
# Links to a contact that have no name to ask for them by, so each is asked for by its field.
BY_FIELD = {("User", "ContactId"): USERS, ("Contact", "ReportsToId"): "people reporting to them",
            ("Order", "BillToContactId"): "orders billed to them",
            ("Order", "ShipToContactId"): "orders shipped to them",
            ("Order", "CustomerAuthorizedById"): "orders they authorized"}  # fmt: skip
FIELD_OF = {name: at for at, name in BY_FIELD.items()}
MANAGER = f"contacts{cleanup.LABELLED}Reports To"
# Lists that only repeat other kinds we read, and what `also_lost` tells the approver of in words.
REPEATS = re.compile(r".*(Share|History|Feed|ChangeEvent)|OpenActivity|CombinedAttachment|NoteAndAttachment"
                     r"|AttachedContentDocument")  # fmt: skip
# Salesforce's own records about an account. The approver is told of these by name, as of any kind we can't read.
# shortcut: from the published object list; settle which kinds move on the first live test org.
OWN_NOTES = re.compile(r"ProcessInstance|EntitySubscription|TopicAssignment|DuplicateRecordItem|RecordAction"
                       r"|FlowRecordRelation")  # fmt: skip
ARCHIVED = frozenset({"Tasks", "Events"})  # Salesforce archives old ones, and a plain query leaves those out
MORE_PAGES = re.compile(re.escape(DATA) + r"/query(All)?/.+")
ADDRESS = re.compile("(Billing|Shipping|Mailing|Other|)(Street|City|State|PostalCode|Country|StateCode|CountryCode"
                     "|Latitude|Longitude|GeocodeAccuracy)")  # fmt: skip
CURRENCY = "CurrencyIsoCode"  # only in an org with more than one currency: what the record's amounts are in
SNAPSHOT_BATCH = 50
NAMES_PER_QUERY = 100  # field names can be 80 letters long, and the query is part of the address
KINDS_PER_QUERY = 20  # Salesforce's limit on lists inside one query
MAX_LINK_PAGES = 200
MERGE_SECONDS = 120.0  # Salesforce's own limit for one call, and a merge is never sent twice
TIME = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?[+-]\d\d)(\d\d)")  # as the REST API writes one
NOT_XML = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")
ENVELOPE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" xmlns:p="urn:partner.soap.sforce.com" '
    'xmlns:o="urn:sobject.partner.soap.sforce.com">'
    f"<s:Header><p:SessionHeader><p:sessionId>{TOKEN_HERE}</p:sessionId></p:SessionHeader></s:Header>"
    "<s:Body><p:merge><p:request><p:masterRecord><o:type>%s</o:type><o:Id>%s</o:Id>%s</p:masterRecord>"
    "<p:recordToMergeIds>%s</p:recordToMergeIds></p:request></p:merge></s:Body></s:Envelope>")  # fmt: skip


DELETED = (
    "Then Salesforce deletes the other record. It stays in the recycle bin for a while, but taking it out would "
    "not bring its links back. Its own history of changes, its Chatter posts and whom it was shared with by hand "
    "may go with it. They are not in the saved file, and neither is any field or record this connection's user is "
    "not allowed to see: ask your Salesforce admin that it sees them all. Nobody should edit these records while "
    "the cleanup runs: a value typed into an empty field at the very moment of its merge could be written over.")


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


# What Salesforce keeps for itself about a record: feeds, insights, routing, copies of what we read under another name.
BEHIND = re.compile(r"(AIInsightValue|AIRecordInsight|AgentWork|ContentDistribution|ContentVersion|EmailBounceEvent"
                    r"|FeedComment|FeedItem|FlowExecutionErrorEvent|MatchingInformation|OutgoingEmail|PendingServiceRouting"
                    r"|PendingServiceRoutingInteractionInfo|UserPrioritizedRecord)\.\w+|CampaignMember\.LeadOrContactId"
                    r"|FlowRecordRelation\.\w+|DuplicateRecordItems|FeedSubscriptionsForEntity|OutgoingEmailRelations"
                    r"|RecordActions")  # fmt: skip
NOT_LISTED = frozenset({400})  # how Salesforce says that a list of links can't be asked for
ALONE = frozenset({"PendingOrderSummaries"})  # seen live: refused with UNSUPPORTED_QUERY for more than one record


class Salesforce:
    crm = NAME
    batch = 200
    owner_fields = frozenset({"OwnerId"})
    adds: Mapping[str, str] = {"accounts": "create", "contacts": "create", "opportunities": "create"}
    merges: Mapping[str, str] = {
        "accounts": "merge_companies", "contacts": "merge_contacts", "leads": "merge_leads"}
    # The kept record's value wins, but for a person's data privacy record.
    decides: Mapping[str, Mapping[str, str]] = {o: {"IndividualId": "the org's own setting"}
                                                for o in ("contacts", "leads")}  # fmt: skip
    merge_seconds: float = MERGE_SECONDS
    usual_seconds: float = 8.0  # seen live
    behind: re.Pattern[str] = BEHIND
    also_lost: Mapping[str, tuple[str, ...]] = {
        "accounts": (DELETED,),
        "contacts": (DELETED, "When both people are in one campaign, or have a role on one deal, Salesforce keeps one "
                    "of the two entries: the saved file has the status or role of each."),
        "leads": (DELETED, "When both people are in one campaign, Salesforce keeps one of the two entries: the saved "
                 "file has the status of each.")}  # fmt: skip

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

    def _query(self, client: Client, soql: str, *, old: bool = False,
               may_refuse: Collection[int] = ()) -> list[dict[str, Any]]:  # fmt: skip
        """`old` also answers with archived records, and with deleted ones."""
        where = ("with_deleted", "GET", f"{DATA}/queryAll") if old else ("query", "GET", f"{DATA}/query")
        reply = wb.reply(client.call(*where, params={"q": soql}, may_refuse=may_refuse))
        return self._all(client, reply, "salesforce: a lookup gave no complete records list")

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
                out[rid] = _said(answer)
        return out

    # --- cleanup: whole records, and merging two (`cleanup.Merger`) ---

    def _describe(self, client: Client, obj: str, part: str) -> list[dict[str, Any]]:
        found = crm.dig(wb.reply(client.call("describe", "GET", f"{DATA}/sobjects/{SOBJECT[obj]}/describe")), part)
        if not isinstance(found, list) or not found or not all(isinstance(f, dict) for f in found):
            raise wb.WritebackError(f"salesforce: the description of {A[obj]} could not be read")
        return found

    def fields(self, client: Client, obj: str) -> dict[str, bool]:
        out = {str(f["name"]): _editable(f) for f in self._describe(client, obj, "fields")
               if crm.text(f.get("name")) and f.get("type") not in NOT_VALUES}
        if "Name" not in out or not all(NAMED.fullmatch(n) for n in out):
            raise wb.WritebackError(f"salesforce: the list of fields of {A[obj]} could not be read")
        return out

    def rules(self, client: Client, obj: str) -> dict[str, list[Any]]:
        """An address, or a person's name, is filled only when what the kept record has of it agrees, and an amount
        only when the two records count in the same currency."""
        address: dict[str, list[str]] = {}
        amounts, numbered, noes = [], [], []
        for f in self._describe(client, obj, "fields"):
            name = str(f.get("name"))
            whole = crm.text(f.get("compoundFieldName")) or ((m := ADDRESS.fullmatch(name)) and m[1])
            if whole and name != whole and f.get("type") not in NOT_VALUES:
                address.setdefault(str(whole).removesuffix("Address"), []).append(name)
            if f.get("type") == "currency":
                amounts.append([CURRENCY, name])
            if f.get("autoNumber") is True:
                numbered.append(name)
            if f.get("type") == "boolean" and cleanup.is_no_field(name):
                noes.append(name)
        return {"together": sorted([*(sorted(a) for a in address.values()), *amounts]), "numbered": sorted(numbered),
                "said_no": sorted(noes)}  # fmt: skip

    def refuses(self, client: Client, obj: str) -> Callable[[cleanup.Snapshot, cleanup.Snapshot], str | None]:
        fields = self._describe(client, obj, "fields")
        outside = {str(f.get("name")) for f in fields if f.get("externalId") is True or f.get("unique") is True}
        masked = {str(f.get("name")) for f in fields if f.get("type") == "encryptedstring"}
        locked = {str(f.get("name")) for f in fields if not _editable(f) and f.get("calculated") is not True
                  and f.get("autoNumber") is not True} - ITS_OWN  # fmt: skip

        unseen = sorted({*reader.ASKED} - {str(f.get("name")) for f in fields}) if obj != "accounts" else []

        def why(keep: cleanup.Snapshot, merge: cleanup.Snapshot) -> str | None:
            if unseen:  # Salesforce keeps the kept record's value, and the other's may be a "leave me alone"
                return (f"Salesforce hides {' and '.join(unseen)} from this connection's user, so a merge could "
                        "lose a request to be left alone: let the user see and edit both first (runbook 1)")
            if "true" in (keep.values.get("IsPersonAccount"), merge.values.get("IsPersonAccount")):
                return "one of them is a person account, not a company" if obj == "accounts" else (
                    "one of them is a person account, which this can't merge")  # fmt: skip
            if "true" in (keep.values.get("IsConverted"), merge.values.get("IsConverted")):
                return "one of the two leads is already converted"
            if merge.links.get(USERS) or "true" in (
                    merge.values.get("IsPartner"), merge.values.get("IsCustomerPortal")):  # fmt: skip
                return "people sign in to a Salesforce portal through the record merged away"
            if tied := sorted(outside & set(merge.values)):
                return f"another system finds the record merged away by its {tied[0]}, and a merge would lose that"
            if lost := sorted(n for n in locked & set(merge.values)
                              if n in masked or keep.values.get(n) != merge.values[n]):
                return f"this connection's user may not edit {lost[0]}, so its value would be lost: allow that first"
            if set(keep.links.get(AT, ())) & set(merge.links.get(AT, ())):
                return "a contact is related to both companies: remove one of the two relations in Salesforce first"
            at, other = keep.values.get("AccountId"), merge.values.get("AccountId")
            if at and other and at != other:
                return "the two are at different companies, and one would lose this contact: merge the companies first"
            told, its = keep.values.get("IndividualId"), merge.values.get("IndividualId")
            if told and its and told != its:
                return ("each has a data privacy record of its own, and one of them may say to leave them alone: give "
                        "both the same one in Salesforce first")  # fmt: skip
            (above, near), (over, by) = ((s.values.get("ParentId"), s.links.get(cleanup.FAMILY, ()))
                                         for s in (keep, merge))  # fmt: skip
            if above != over and (above in by or over in near):
                return "one of the two is the parent of the other's parent, and the merge would make a loop"
            return None

        return why

    def kinds(self, client: Client, obj: str, rid: str) -> tuple[list[str], list[str]]:
        """What else a record can be linked to in this org, tried on one record, and what isn't read: what this user
        can't, a link with no name to ask for it by, and Salesforce's own records."""
        readable, unread = [], []
        for c in self._describe(client, obj, "childRelationships"):
            name, of = crm.text(c.get("relationshipName")), str(c.get("childSObject"))
            if obj == "contacts" and (by := BY_FIELD.get((of, str(c.get("field"))))):
                try:  # asked for by itself: the relationship may have no name
                    self._by_field(client, by, [rid], may_refuse=() if by == USERS else NOT_LISTED)
                    readable.append(by)
                except CallFailed as err:
                    if by == USERS or err.status not in NOT_LISTED:  # no merge without knowing who signs in through it
                        raise
                    unread.append(by)
                continue
            if name == CHILDREN or c.get("deprecatedAndHidden") is True or REPEATS.fullmatch(of):
                continue
            if name is None or OWN_NOTES.fullmatch(of):
                unread.append(name or f"{of}.{c.get('field')}")
                continue
            if not NAMED.fullmatch(name):
                raise wb.WritebackError(f"salesforce: the kinds of link {A[obj]} has could not be read")
            try:
                self._linked(client, obj, [rid], [name], may_refuse=NOT_LISTED)
                readable.append(name)
            except CallFailed as err:
                if err.status not in NOT_LISTED:  # anything else stops the plan
                    raise
                unread.append(name)
        return sorted(readable), sorted(unread)

    def snapshot(self, client: Client, obj: str, rids: Sequence[str], names: Sequence[str],
                 more: Sequence[str] = ()) -> dict[str, cleanup.Snapshot]:  # fmt: skip
        out: dict[str, cleanup.Snapshot] = {}
        for i in range(0, len(rids), SNAPSHOT_BATCH):
            some, values = rids[i:i + SNAPSHOT_BATCH], dict[str, dict[str, Any]]()
            for n in range(0, len(names), NAMES_PER_QUERY):
                part = self.read(client, obj, some, names[n:n + NAMES_PER_QUERY])
                if n and set(part) != set(values):
                    raise wb.WritebackError(f"salesforce: {A[obj]} came or went while it was read")
                for rid, found in part.items():
                    values.setdefault(rid, {}).update(found)
            links: dict[str, dict[str, set[str]]] = {rid: {} for rid in values}
            kinds = [CHILDREN] * (obj == "accounts") + [k for k in more if k not in FIELD_OF and k not in ALONE]
            groups = [kinds[n:n + KINDS_PER_QUERY] for n in range(0, len(kinds), KINDS_PER_QUERY)]
            for group in [*groups, *([k] for k in more if k in ALONE)] if values else []:
                for rid, by_kind in self._linked_apart(client, obj, sorted(values), group).items():
                    links[rid] |= by_kind
            for by in (k for k in more if k in FIELD_OF and values):
                for rid, linked in self._by_field(client, by, sorted(values)).items():
                    links[rid][by] = linked
            for rid, found in values.items():
                kept = {k: _text(v) for k, v in found.items() if v is not None and v != ""}
                if parent := kept.get("ParentId"):
                    links[rid].setdefault(cleanup.FAMILY, set()).add(parent)
                    links[rid][PARENT] = {parent}
                if manager := kept.get("ReportsToId"):
                    links[rid][MANAGER] = {manager}
                out[rid] = cleanup.Snapshot(kept, {k: cleanup.in_order(v) for k, v in links[rid].items()})
        return out

    def _by_field(self, client: Client, by: str, rids: Sequence[str],
                  may_refuse: Collection[int] = ()) -> dict[str, set[str]]:  # fmt: skip
        of, field = FIELD_OF[by]
        soql = f"SELECT Id, {field} FROM {of} WHERE {field} IN ({_ids(rids)})"  # nosec B608
        out: dict[str, set[str]] = {}
        for r in self._query(client, soql, may_refuse=may_refuse):
            if r.get(field) not in rids or not ID.fullmatch(str(r.get("Id"))):
                raise wb.WritebackError(_short("portal users" if by == USERS else by, "contacts"))
            out.setdefault(r[field], set()).add(str(r["Id"]))
        return out

    def _linked_apart(self, client: Client, obj: str, rids: Sequence[str],
                      kinds: Sequence[str]) -> dict[str, dict[str, set[str]]]:  # fmt: skip
        """Every link, though Salesforce answers some lists for one record and refuses them for two: what it refuses
        together is asked for in smaller parts, down to one list of one record. Refused even then, it is an error."""
        if len(kinds) == len(rids) == 1:
            return self._linked(client, obj, rids, kinds)
        try:
            return self._linked(client, obj, rids, kinds, may_refuse=NOT_LISTED)
        except CallFailed as err:
            if err.status not in NOT_LISTED:
                raise
        out: dict[str, dict[str, set[str]]] = {rid: {} for rid in rids}
        half = len(kinds) // 2
        parts = [(rids, kinds[:half]), (rids, kinds[half:])] if half else [([rid], kinds) for rid in rids]
        for some, group in parts:
            for rid, by_kind in self._linked_apart(client, obj, some, group).items():
                out[rid] |= by_kind
        return out

    def _linked(self, client: Client, obj: str, rids: Sequence[str],
                kinds: Sequence[str], may_refuse: Collection[int] = ()) -> dict[str, dict[str, set[str]]]:  # fmt: skip
        """The ids of everything linked to each record, by kind, all pages. Anything but a whole answer is an error:
        a list that came back short would be saved as if it were whole."""
        out: dict[str, dict[str, set[str]]] = {rid: {} for rid in rids}
        for old in (False, True):
            if some := [k for k in kinds if (k in ARCHIVED) is old]:
                self._linked_of(client, obj, out, some, old, may_refuse)
        return out

    def _linked_of(self, client: Client, obj: str, out: dict[str, dict[str, set[str]]], kinds: Sequence[str],
                   old: bool, may_refuse: Collection[int]) -> None:  # fmt: skip
        alive = " WHERE IsDeleted = false" if old else ""  # asked for archived records, Salesforce adds deleted ones
        # Kinds passed the naming rules, and each id is 18 letters and digits.
        also = {k: ("ContactId",) if obj == "accounts" else TIED[k] for k in kinds
                if k in (TIED if obj != "accounts" else (SHARED,))}  # fmt: skip
        lists = ", ".join(f"(SELECT {', '.join(('Id', *also.get(k, ())))} FROM {k}{alive})" for k in kinds)  # nosec B608
        soql = f"SELECT Id, {lists} FROM {SOBJECT[obj]} WHERE Id IN ({_ids(sorted(out))})"  # nosec B608
        found = {str(r.get("Id")): r for r in self._query(client, soql, old=old, may_refuse=may_refuse)}
        if set(found) != set(out):
            raise wb.WritebackError(f"salesforce: {A[obj]} came or went while it was read")
        for rid, r in found.items():
            lower = {str(k).lower(): v for k, v in r.items()}
            for kind in kinds:
                if kind.lower() not in lower:
                    raise wb.WritebackError(_short(kind, obj))
                if (page := lower[kind.lower()]) is None:  # none of this kind
                    continue
                linked = self._all(client, page, _short(kind, obj))
                to, *how = also.get(kind, ("Id",))
                if obj == "accounts" and kind == SHARED:  # both the row and the contact it is about
                    _put(out[rid], AT, linked, to, obj)
                    to = "Id"
                _put(out[rid], cleanup.FAMILY if kind == CHILDREN else kind, linked, to, obj)
                for name in how:  # in what role, or with what status: saved, since a merge may drop one of two
                    for x in linked:
                        if said := crm.text(x.get(name)):
                            out[rid].setdefault(f"{kind}{cleanup.LABELLED}{said}", set()).add(str(x.get(to)))

    def _all(self, client: Client, page: Any, short: str) -> list[dict[str, Any]]:
        """Every record of a list that may go on for more pages. Records inside records count toward a page, so even a
        few accounts with many links can come on several."""
        out: list[dict[str, Any]] = []
        for _ in range(MAX_LINK_PAGES):
            records = crm.dig(page, "records")
            if not isinstance(records, list) or not all(isinstance(x, dict) for x in records):
                break
            out += records
            if crm.dig(page, "done") is True:
                return out
            path = str(crm.dig(page, "nextRecordsUrl"))
            if not (more := MORE_PAGES.fullmatch(path)):
                break
            page = wb.reply(client.call("with_deleted" if more[1] else "query", "GET", path))
        raise wb.WritebackError(short)

    def merge(self, client: Client, obj: str, keep: str, merge: str, fill: Mapping[str, str]) -> str:
        """Salesforce keeps the kept record's values and moves what is linked, but leaves its empty fields empty: the
        other's values for those go in the same call, so both happen or neither does."""
        if bad := sorted(n for n, v in fill.items() if NOT_XML.search(v)):
            raise _refused(self.merges[obj], f"UNSENDABLE_TEXT_IN_{bad[0]}")
        cells = "".join(f"<o:{n}>{_xml(v)}</o:{n}>" for n, v in sorted(fill.items()))
        body = ENVELOPE % (SOBJECT[obj], keep, cells, merge)
        said = client.call(self.merges[obj], "POST", SOAP, xml=body).body.decode("utf-8", "replace")
        # A refusal of the call as a whole is a SOAP fault, sent as HTTP 500: like any 500, it is settled by reading.
        if (ok := _tag(said, "success")) == "false":
            raise _refused(self.merges[obj], _tag(said, "statusCode") or "error")
        if ok != "true" or _tag(said, "id") != keep:
            raise wb.Unknown()
        return keep

    def check_links(self, client: Client, obj: str) -> None:
        """For the connection test: the user can read everything a merge needs, on the first record there is."""
        first = self._query(client, f"SELECT Id FROM {SOBJECT[obj]} LIMIT 1")  # nosec B608
        names = sorted(self.fields(client, obj))
        for rid in [str(r.get("Id")) for r in first]:
            self.snapshot(client, obj, [rid], names, self.kinds(client, obj, rid)[0])

    # --- loading a file (`load.Loader`) ---

    def everyone(self, client: Client, obj: str, names: Sequence[str]) -> dict[str, load.Record]:
        at = "AccountId" if obj in ("contacts", "opportunities") else ""
        # Names passed the naming rules; the object comes from SOBJECT, a constant.
        soql = f"SELECT {', '.join(dict.fromkeys(['Id', *names, *([at] if at else [])]))} FROM {SOBJECT[obj]}"  # nosec B608
        out = {}
        for r in self._query(client, soql):
            if not ID.fullmatch(rid := str(r.get("Id"))):
                raise wb.WritebackError(f"salesforce: the list of {cleanup.PLURAL[obj]} could not be read")
            out[rid] = load.Record({n: _text(v) for n in names if (v := r.get(n)) not in (None, "")},
                                   crm.text(r.get(at)) or "")  # fmt: skip
        return out

    def stages(self, client: Client) -> list[load.Stage]:
        soql = "SELECT MasterLabel, ApiName, IsClosed, IsWon FROM OpportunityStage WHERE IsActive = true"
        out = [load.Stage((str(r.get("MasterLabel")), str(r.get("ApiName"))), "", {"StageName": str(r.get("ApiName"))},
                          "won" if r.get("IsWon") is True else "lost" if r.get("IsClosed") is True else "open")
               for r in self._query(client, soql)]  # fmt: skip
        if not out:
            raise wb.WritebackError("salesforce: the deal stages could not be read")
        return out

    def create(self, client: Client, obj: str, rows: Sequence[load.New],
               fields: Mapping[str, wb.Field]) -> dict[str, load.Told]:  # fmt: skip
        """Each row is answered on its own, in the order sent. A duplicate rule may refuse one: never forced through."""
        records = [{"attributes": {"type": SOBJECT[obj]}, **{k: wire(v, fields[k]) for k, v in x.values.items()},
                    **({"AccountId": x.company} if x.company else {})} for x in rows]  # fmt: skip
        try:
            reply = client.call("create", "POST", f"{DATA}/composite/sobjects",
                                body={"allOrNone": False, "records": records}).json()  # fmt: skip
        except ValueError:
            raise wb.Unknown() from None
        if not isinstance(reply, list) or len(reply) != len(rows):
            raise wb.Unknown()
        out = {}
        for x, answer in zip(rows, reply, strict=True):
            if crm.dig(answer, "success") is not True:
                out[x.item] = load.Told(None, _said(answer))
            elif ID.fullmatch(rid := str(crm.dig(answer, "id"))):
                out[x.item] = load.Told(rid)
        return out

    def look(self, client: Client) -> None:
        self._query(client, "SELECT Id FROM Organization LIMIT 1")

    def page(self, account: str, obj: str, rid: str) -> str:
        return f"https://{account}/{rid}"

    def now_at(self, client: Client, obj: str, rid: str) -> str | None:
        for _ in range(MAX_LINK_PAGES):  # one merged into one that was merged in turn
            soql = (f"SELECT Id, IsDeleted, MasterRecordId FROM {SOBJECT[obj]} WHERE "  # nosec B608
                    f"Id IN ({_ids([rid])})")  # fmt: skip
            reply = wb.reply(client.call("with_deleted", "GET", f"{DATA}/queryAll", params={"q": soql}))
            rows = crm.dig(reply, "records")
            if rows == [] and crm.dig(reply, "done") is True:
                return None  # gone from the recycle bin too
            row = rows[0] if isinstance(rows, list) and len(rows) == 1 else None
            gone, into = crm.dig(row, "IsDeleted"), crm.dig(row, "MasterRecordId")
            if crm.dig(row, "Id") != rid or not isinstance(gone, bool) or not (into is None or ID.fullmatch(str(into))):
                break  # not a "gone": taking it for one would leave links out of the files
            if not gone:
                return rid
            if into is None:
                return None
            rid = str(into)
        raise wb.WritebackError(f"salesforce: whether {A[obj]} is still there could not be read")


def _said(answer: Any) -> str:
    """The error code Salesforce gives one record it refused."""
    errors = crm.dig(answer, "errors")
    code = crm.text(crm.dig(errors[0], "statusCode")) if isinstance(errors, list) and errors else None
    return code if code and wb.CODE.fullmatch(code) else "error"


def _editable(f: Mapping[str, Any]) -> bool:
    """Whether a merge can carry this field's value over. An encrypted one may be read as asterisks, never the value."""
    return (f.get("updateable") is True and f.get("calculated") is not True and f.get("type") != "encryptedstring"
            and f.get("name") != UNREAD)


def _short(kind: str, obj: str) -> str:
    return f"salesforce: the {kind} linked to {A[obj]} could not be read in full"


def _put(found: dict[str, set[str]], key: str, linked: Sequence[Mapping[str, Any]], field: str, obj: str) -> None:
    ids = {str(x.get(field)) for x in linked}
    if not all(ID.fullmatch(i) for i in ids):
        raise wb.WritebackError(_short(key.split(cleanup.LABELLED)[0], obj))
    if ids:
        found[key] = ids


def _text(value: Any) -> str:
    return ("true" if value else "false") if isinstance(value, bool) else str(value)


def _xml(value: str) -> str:
    """A value as XML text. A bare carriage return would come out as a line feed, and a time zone needs its colon."""
    if m := TIME.fullmatch(value):
        value = f"{m[1]}:{m[2]}"
    return html.escape(value).replace("\r", "&#13;")


def _tag(said: str, name: str) -> str | None:
    """The text of the one element of this name, or None if there is none or more than one. The answer is a few known
    lines, so no XML parser is let loose on it."""
    found = re.findall(rf"<(?:\w+:)?{name}(?:\s[^<>]*)?>([^<>]*)</", said)
    return found[0] if len(found) == 1 else None


def _refused(operation: str, code: str) -> CallFailed:
    return CallFailed("salesforce-write", operation, 400, code, json.dumps({"errorCode": code}).encode())


ADAPTER = Salesforce()
wb.ADAPTERS[NAME] = ADAPTER
cleanup.MERGERS[NAME] = ADAPTER
load.LOADERS[NAME] = ADAPTER
ig.register(ig.Provider(
    "salesforce-write", "crm_write", "Salesforce write-back", "https://login.salesforce.com", ("token",),
    reads={"describe": f"{DATA}/sobjects/", "query": f"{DATA}/query", "with_deleted": f"{DATA}/queryAll"},
    writes={"update": f"{DATA}/composite/sobjects", "create": f"{DATA}/composite/sobjects",
            "merge_companies": SOAP, "merge_contacts": SOAP, "merge_leads": SOAP},
    test=cleanup.tested(ADAPTER, ADAPTER.check_links),
    # A live org refuses an update that carries one (IDEMPOTENCY_NOT_SUPPORTED). An update sets fixed values, so a retry
    # changes nothing more, and a merge is never sent twice.
    write_key=False,
    headers=lambda s: {"Authorization": f"Bearer {s.get('access_token') or s['token']}"},
    # An access token lasts hours and a cleanup comes once a month, so it can sign in with the app the import uses.
    or_needs=ig.APP_NEEDS, oauth=ig.OAuth("{instance_url}" + reader.TOKEN_PATH, grant="client_credentials"),
    settings=("fields", "phones", "max_records", "max_fixes", "score_field", "owner_field", "max_merges",
              "merge_records", "max_adds", "approver", "instance_url"),
    check_settings=_check, base_for=_instance,
))  # fmt: skip
