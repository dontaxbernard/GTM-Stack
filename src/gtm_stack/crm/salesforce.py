"""Salesforce, read-only: Accounts, Contacts and Opportunities through the REST query API (SOQL).

Auth is an OAuth access token for a user who can read those objects, sent as `Authorization: Bearer`, against
the org's own instance URL (`https://<org>.my.salesforce.com`). With a connected app's client id and secret, the
token is fetched with the client-credentials flow when a run starts and again if it expires mid-run, so a
scheduled sync needs no one to paste a token. The queries are built only from constant field lists and
mapping-file names checked against Salesforce's naming rules, never from record values.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import CallFailed, Client, Monitor, Transport
from gtm_stack.crm import mapping as fieldmap

API = "/services/data/v61.0/query"
TOKEN_PATH = "/services/oauth2/token"  # nosec B105: a URL path, not a secret
SOBJECT = {"accounts": "Account", "contacts": "Contact", "opportunities": "Opportunity",
           "leads": "Lead"}
# Read whatever the mapping says; these too, because the row needs them whatever the mapping.
FIXED = {
    "accounts": ["Id", "SystemModstamp"],
    "contacts": ["Id", "AccountId", "SystemModstamp"],
    "opportunities": ["Id", "AccountId", "CreatedDate", "CloseDate", "IsClosed", "IsWon", "SystemModstamp"],
    "leads": ["Id", "Company", "Title", "Email", "CreatedDate", "IsConverted", "SystemModstamp"],
}
# What Salesforce answers when the integration user may not read an object, or one of its fields.
HIDDEN = frozenset({"INVALID_TYPE", "INVALID_FIELD"})
OPTED_OUT = "HasOptedOutOfEmail"
PHONES = ("Phone", "MobilePhone")
ASKED = ("DoNotCall", OPTED_OUT)  # how a contact or a lead says "leave me alone"; a new org hides both from everyone
# Fields an import can do without. One set up before they were read must keep working, so a table whose user may not see
# some of them is read again without those, and the import names them.
LATER = {"accounts": ("LastActivityDate",), "opportunities": ("LastActivityDate", "HasOpenActivity", "HasOverdueTask"),
         "contacts": (*ASKED, *PHONES), "leads": ASKED}  # fmt: skip
HOSTS = (".my.salesforce.com",)  # My Domain hosts, sandboxes too (<org>--<box>.sandbox.my.salesforce.com)
MAX_SIGN_INS = 3  # per run: a token that keeps expiring at once is a broken app, not a slow run


def soql(obj: str, fields: list[str], since: str | None, *, one: bool = False) -> str:
    """One object's query. `since` is ISO-8601 UTC text this code wrote (`crm.timestamp`), checked again here
    because it becomes a SOQL datetime literal."""
    # Field names passed the mapping's name check; the object comes from SOBJECT, a constant.
    query = f"SELECT {', '.join(fields)} FROM {SOBJECT[obj]}"  # nosec B608
    if one:
        return f"{query} LIMIT 1"
    if since is None:
        return query
    if crm.timestamp(since) != since:
        raise crm.ImportFailed("bad_sync_time", f"salesforce {obj}: the sync start time is unreadable")
    return f"{query} WHERE SystemModstamp >= {since}"


def _query(client: Client, obj: str, query: str, max_pages: int,
           reauth: Callable[[], bool] | None) -> Iterator[dict[str, Any]]:  # fmt: skip
    total: list[Any] = []
    received = 0

    def fetch(cursor: str | None, page: int) -> tuple[list[Any], str | None]:
        nonlocal received
        where = f"salesforce {obj} page {page}"
        # The first page sends the query; later pages follow `nextRecordsUrl`, a path under the same query URL.
        path, params = (API, {"q": query}) if cursor is None else (cursor, None)
        body = crm.get_json(client, "query", path, params, where, reauth=reauth)
        records = body.get("records") if isinstance(body, dict) else None
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise crm.ImportFailed("no_records_list", f"{where}: reply has no records list")
        if page == 1:
            total.append(body.get("totalSize"))
        nxt = None if body.get("done") is True else crm.text(body.get("nextRecordsUrl"))
        if nxt is not None and not nxt.startswith(API + "/"):
            raise crm.ImportFailed("bad_next_page", f"{where}: next-page link is not a query page")
        received += len(records)
        # Salesforce says how many records the query matched: a page lost on the way fails here, not silently.
        if nxt is None and isinstance(total[0], int) and total[0] != received:
            raise crm.ImportFailed("count_mismatch",
                                   f"salesforce {obj}: got {received} records, the query matched {total[0]}")
        return records, nxt

    return crm.pages(fetch, f"salesforce {obj}", max_pages)


def instance(url: str) -> str:
    """`https://<host>` for a bare https Salesforce host. The token goes wherever this points, so no path, port,
    query or login is allowed."""
    parts = urlsplit(url.strip())
    host = parts.hostname or ""
    if (parts.scheme != "https" or not host.endswith(HOSTS) or parts.netloc.lower() != host or parts.path.strip("/")
            or parts.query):
        raise crm.ImportFailed("bad_instance_url", "salesforce: the instance URL must be https://<org>.my.salesforce.com")
    return f"https://{host}"


def sign_in(instance_url: str, client_id: str, client_secret: str, *, transport: Transport,
            audit: guard.AuditSink, monitor: Monitor, sleep: Callable[[float], None] = time.sleep) -> str:  # fmt: skip
    """An access token from the org's own token endpoint (client-credentials flow, run as the connected app's
    integration user). A POST that changes nothing, declared as such; the secret is sent only there."""
    if not client_id.strip() or not client_secret.strip():
        raise crm.ImportFailed("no_token", "salesforce: no client id or secret given")
    base = instance(instance_url)
    client = crm.sign_in_client(base, TOKEN_PATH, transport=transport, audit=audit, monitor=monitor, sleep=sleep)
    form = {"grant_type": "client_credentials", "client_id": client_id.strip(), "client_secret": client_secret.strip()}
    try:
        body = client.call("token", "POST", TOKEN_PATH, form=form).json()
    except CallFailed as err:
        hint = ("the client id or secret was refused, or the client-credentials flow is off"
                if err.status in (400, 401) else f"HTTP {err.status}")  # fmt: skip
        raise crm.ImportFailed("sign_in_failed", f"salesforce sign-in: {hint}") from None
    except ValueError:
        raise crm.ImportFailed("not_json", "salesforce sign-in: reply is not JSON") from None
    token = body.get("access_token") if isinstance(body, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise crm.ImportFailed("sign_in_failed", "salesforce sign-in: no access token in the reply")
    return token


def recipients(instance_url: str, token: str, ids: Sequence[str], *, transport: Transport, audit: guard.AuditSink,
               monitor: Monitor, mapping: fieldmap.Mapping_ | None = None, people: bool = False,
               calls: bool = False,
               sleep: Callable[[float], None] = time.sleep) -> dict[str, crm.Recipient]:  # fmt: skip
    """These contacts' current addresses and email opt-outs. A contact that is gone, or has no address, is left out.
    A user who can't read the opt-out field gets an error here, never an address with its opt-out unknown. `people`:
    their names too, and those without an address; `calls`: also their numbers and "do not call", which the user must
    be able to read."""
    if not all(re.fullmatch(r"[A-Za-z0-9]{18}", i) for i in ids):  # they join the query
        raise crm.ImportFailed("bad_id", "salesforce: a contact id is not 18 letters and digits")
    client = crm.read_only_client("salesforce", instance(instance_url), {"query": API}, token,
                                  transport=transport, audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    m = mapping or fieldmap.default("salesforce")
    fields, out = ["Id", *m.fields["email"], OPTED_OUT, *(["Name", "FirstName"] if people else [])], {}
    if calls:
        def ask(some: list[str], one: bool = False) -> Iterator[dict[str, Any]]:
            return _query(client, "contacts", soql("contacts", some, None, one=one), 10, None)

        own = [f for f in m.fields["do_not_call"] if not m.same(f, "DoNotCall")]
        more = [*PHONES, *own]
        hidden = _hidden(more, ask)
        fields += ["DoNotCall", *(f for f in more if f not in hidden)]
    for at in range(0, len(ids), 100):
        some = "', '".join(ids[at:at + 100])
        for r in _query(client, "contacts", f"{soql('contacts', fields, None)} WHERE Id IN ('{some}')", 10, None):
            if (address := crm.text(m.pick(r, "email"))) is not None or people:
                if not isinstance(r.get(OPTED_OUT), bool):
                    raise crm.ImportFailed("no_opt_out", f"salesforce contacts: a reply has no {OPTED_OUT}")
                out[str(r.get("Id"))] = crm.Recipient(
                    address or "", r[OPTED_OUT], crm.text(r.get("Name")) or "", crm.text(r.get("FirstName")) or "",
                    next(filter(None, (crm.text(r.get(f)) for f in PHONES)), ""),
                    crm.refused(r.get("DoNotCall")) or m.said_no(r, "do_not_call"))  # fmt: skip
    return out


def owners(instance_url: str, token: str, ids: Sequence[str], *, transport: Transport, audit: guard.AuditSink,
           monitor: Monitor, sleep: Callable[[float], None] = time.sleep) -> dict[str, str]:  # fmt: skip
    """The names of the people who own records, by their id; one that is a queue, or gone, is left out."""
    client = crm.read_only_client("salesforce", instance(instance_url), {"query": API}, token,
                                  transport=transport, audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    good, out = [i for i in ids if re.fullmatch(r"[A-Za-z0-9]{18}", i)], {}  # they join the query
    for at in range(0, len(good), 100):
        some = "', '".join(good[at:at + 100])
        for r in _query(client, "owners", f"SELECT Id, Name FROM User WHERE Id IN ('{some}')", 10, None):  # nosec B608
            if name := crm.text(r.get("Name")):
                out[str(r.get("Id"))] = name
    return out


def pull(instance_url: str, token: str, *, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
         sleep: Callable[[float], None] = time.sleep, max_pages: int = crm.MAX_PAGES,
         mapping: fieldmap.Mapping_ | None = None, since: Mapping[str, str] | None = None,
         renew: Callable[[], str] | None = None, sink: Callable[[crm.Import], None] | None = None,
         flush_every: int = 5_000) -> crm.Import:  # fmt: skip
    """Every record, or those modified since each table's time in `since`. `renew` fetches a fresh token when the
    current one expires mid-run (at most `MAX_SIGN_INS` times)."""
    client = crm.read_only_client("salesforce", instance(instance_url), {"query": API}, token,
                                  transport=transport, audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    sign_ins = 0

    def reauth() -> bool:
        nonlocal sign_ins
        if renew is None or sign_ins >= MAX_SIGN_INS:
            return False
        sign_ins += 1
        client.headers["Authorization"] = f"Bearer {renew()}"
        return True

    imp = crm.Import("salesforce", mapping, sink, flush_every)
    m = imp.fields
    for obj in SOBJECT:
        start = (since or {}).get(obj)

        def ask(fields: list[str], one: bool = False, obj: str = obj,
                start: str | None = start) -> Iterator[dict[str, Any]]:  # fmt: skip
            return _query(client, obj, soql(obj, fields, start, one=one), max_pages, reauth)

        for r in _records(imp, obj, ask):
            imp.saw(obj, r.get("SystemModstamp"))
            if obj == "accounts":
                crm.add_account(imp, r.get("Id"), name=m.pick(r, "name"), website=m.pick(r, "domain"),
                                industry=m.pick(r, "industry"), employees=m.pick(r, "employees"),
                                region=m.pick(r, "region"), owner=m.pick(r, "owner"), signals=m.signals(r),
                                unproven_kinds=crm.unchecked(m, r), activity=m.pick(r, "company_activity"))  # fmt: skip
            elif obj == "contacts":
                crm.add_contact(imp, r.get("Id"), account=r.get("AccountId"), email=m.pick(r, "email"),
                                role=m.pick(r, "role"), verified=m.pick(r, "verified_at"))  # fmt: skip
                crm.add_lead(imp, r.get("Id"), lead=False, account=r.get("AccountId"), email=m.pick(r, "email"),
                             phones=[r.get(f) for f in PHONES], created=None,
                             do_not_call=crm.refused(r.get("DoNotCall")) or m.said_no(r, "do_not_call"),
                             email_opt_out=crm.refused(r.get(OPTED_OUT)))  # fmt: skip
            elif obj == "leads":
                # A lead whose "leave me alone" can't be seen counts as having said it.
                hidden = any(f not in r for f in ASKED)
                crm.add_lead(imp, r.get("Id"), account=None, company=r.get("Company"), role=r.get("Title"),
                             email=r.get("Email"), phones=[r.get(f) for f in m.fields["lead_phone"]],
                             created=r.get("CreatedDate"), status=m.pick(r, "lead_status"),
                             owner=m.pick(r, "lead_owner"), activity=m.pick(r, "lead_activity"),
                             next_activity=m.pick(r, "lead_next"), do_not_call=hidden or m.said_no(r, "do_not_call"),
                             email_opt_out=hidden or crm.refused(r.get(OPTED_OUT)),
                             moved_on=crm.yes(r.get("IsConverted")))  # fmt: skip
            else:
                crm.add_deal(imp, r.get("Id"), account=r.get("AccountId"), stage=m.pick(r, "stage"),
                             amount=m.pick(r, "amount"), created=r.get("CreatedDate"), closed=r.get("CloseDate"),
                             is_closed=r.get("IsClosed"), is_won=r.get("IsWon"),
                             loss_reason=m.pick(r, "loss_reason"), owner=m.pick(r, "deal_owner"),
                             activity=m.pick(r, "deal_activity"), next_activity=m.pick(r, "deal_next"),
                             open_task=crm.yes(r.get("HasOpenActivity")),
                             overdue_task=crm.yes(r.get("HasOverdueTask")),
                             currency=m.pick(r, "currency"))  # fmt: skip
    return imp


def _wanted(m: fieldmap.Mapping_, obj: str) -> tuple[list[str], list[str]]:
    """The fields to ask one object for: those every import needs, and those it can do without."""
    def once(fields: Iterable[str], but: Sequence[str] = ()) -> list[str]:
        out: list[str] = []
        for f in fields:
            if not any(m.same(f, x) for x in (*but, *out)):
                out.append(f)
        return out

    # A "do not call" field of the company's own is on leads, and may be on contacts too.
    spare = once((*LATER.get(obj, ()), *(m.fields["do_not_call"] if obj == "contacts" else ())))
    return once((*FIXED[obj], *m.properties(obj)), spare), spare


def _records(imp: crm.Import, obj: str, ask: Callable[..., Iterator[dict[str, Any]]]) -> Iterator[dict[str, Any]]:
    """The records, with as many of the fields as the integration user may see. Leads they may not read are noted on the
    import instead of stopping it, because an org may not use them."""
    need, spare = _wanted(imp.fields, obj)
    hidden: list[str] = []
    while True:
        some = False
        try:
            for r in ask([*need, *spare]):
                some = True
                yield r
        except crm.ImportFailed as err:
            if err.code == "INVALID_FIELD" and not some and not hidden and (hidden := _hidden(spare, ask)):
                spare = [f for f in spare if f not in hidden]
                continue
            if obj != "leads" or err.code not in HIDDEN:
                raise
            imp.unread["leads"] = str(err)
        if hidden and obj not in imp.unread:
            imp.partly[obj] = hidden
        if obj == "contacts":
            imp.no_calls_read = "DoNotCall" in spare
        return


def _hidden(fields: Sequence[str], ask: Callable[..., Iterator[dict[str, Any]]]) -> list[str]:
    """Which of these fields the user may not see, each asked for by itself: the refusal of a whole list names one at
    most."""
    out = []
    for f in fields:
        try:
            list(ask(["Id", f], one=True))
        except crm.ImportFailed as err:
            if err.code != "INVALID_FIELD":
                raise
            out.append(f)
    return out
