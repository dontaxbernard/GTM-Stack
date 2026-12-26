"""Read a real CRM into the warehouse: one shape for every CRM, read-only by construction.

Each adapter (`hubspot`, `salesforce`) pages through the CRM's list API with `core.client.Client`
and returns an `Import`: rows for `segments`, `accounts`, `contacts` and `opportunities`, plus a count of every
record's outcome. The policy declares reads only, so any write is denied (GG3). Contact emails are hashed here,
before a row exists; the token never leaves the request headers.
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client, Monitor, Transport
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm import person_ids
from gtm_stack.data import warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.quality import dedupe, plausible

TABLES = ("segments", "accounts", "contacts", "opportunities", "signals", "leads")
# shortcut: every mapped signal counts at one strength (with a good fit it qualifies, see outbound.QUALIFY_AT);
# take a strength per kind from the mapping file once a company asks to weigh them.
SIGNAL_STRENGTH = 0.8
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# Sites that host many businesses' pages: one as a website says nothing about which company it is.
SHARED_SITES = frozenset({"facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com", "linktr.ee",
                          "yelp.com", "google.com", "tiktok.com", "youtube.com", "threads.net",
                          "t.me", "wa.me", "etsy.com", "amazon.com", "crunchbase.com"})  # fmt: skip
# A backstop only (10M records at HubSpot's 100 a page); a repeating cursor is the real loop guard.
MAX_PAGES = 100_000
# Vendor error codes worth a clear message. The reply body is read for its code only and never repeated.
ERROR_CODES = {
    "MISSING_SCOPES": "the token is missing a read scope",
    "REQUEST_LIMIT_EXCEEDED": "the CRM's daily API limit is used up",
    "INVALID_SESSION_ID": "token expired or invalid",
    "INVALID_FIELD": "a field is misspelled or hidden from this user (field-level security)",
    "INVALID_TYPE": "an object is hidden from this user",
}


# Why an import stopped, as a closed set: the run-health record keeps only this code, never the message.
FAILURE_KINDS = frozenset({"bad_file",
                           "no_token", "refused", "not_json", "no_records_list", "bad_next_page", "count_mismatch",
                           "bad_instance_url", "cursor_repeats", "too_many_pages", "bad_sync_time",
                           "sign_in_failed", "bad_id", "no_opt_out", "follow_ups"})  # fmt: skip


# Record ids kept per unreadable field; the count is always complete.
BLANKED_IDS_KEPT = 5
# SQLite stores integers as signed 64-bit; a larger number would stop the batch it is in.
INT_RANGE = range(-(2**63), 2**63)
# Stored for an activity date that is there but can't be read: something happened, nobody knows when.
UNREADABLE = "unreadable"
# HubSpot's lifecycle stages past being a lead.
PAST_LEAD = frozenset({"opportunity", "customer", "evangelist"})


class ImportFailed(RuntimeError):
    """The import stopped. The message names the CRM, object and page, never the token or a record's values;
    `kind` is one of FAILURE_KINDS, `code` the CRM's own error code when it gave one."""

    def __init__(self, kind: str, message: str, code: str | None = None) -> None:
        if kind not in FAILURE_KINDS:
            raise ValueError(f"unknown import failure kind: {kind!r}")
        super().__init__(message)
        self.kind = kind
        self.code = code


@dataclass
class Import:
    crm: str
    mapping: fieldmap.Mapping_ | None = None  # None: each CRM's standard fields
    # Called with the import once `flush_every` rows are waiting; it writes them and empties `tables` (`take`), so
    # a large CRM streams into the warehouse page by page instead of being held in memory.
    sink: Callable[[Import], None] | None = None
    flush_every: int = 5_000
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: {t: [] for t in TABLES})
    # "<object>:loaded" or "<object>:skipped:<reason>"; per object, the counts add up to what the CRM returned.
    counts: Counter[str] = field(default_factory=Counter)
    # Every loaded id per table, so a record sent twice is counted, not a crash.
    ids: set[tuple[str, str]] = field(default_factory=set)
    # Per object, the newest last-modified time read (ISO-8601 UTC): where the next incremental sync starts.
    newest: dict[str, str] = field(default_factory=dict)
    # "<table>.<field>": values that were present but unreadable (a website that is not a host, a number too large
    # to store, a date out of range). The record is loaded with that field empty, so one bad value never stops a
    # sync; `blanked_ids` keeps the first few record ids per field so someone can fix them in the CRM.
    blanked: Counter[str] = field(default_factory=Counter)
    blanked_ids: dict[str, list[str]] = field(default_factory=dict)
    # Each contact's work-address domain, to check it against their company's. Kept in memory for one whole import and
    # never written; a sync, which reads only what changed, keeps none.
    mail: dict[str, str] = field(default_factory=dict)
    # Deals the source calls both won and lost, by their id here.
    clash: set[str] = field(default_factory=set)
    # The first few companies whose signals were left out because their source is not known to be about them.
    unproven_ids: list[str] = field(default_factory=list)
    # Tables the token may not read, and why. Only leads may be missing: everything else stops the import.
    unread: dict[str, str] = field(default_factory=dict)
    # Tables read without these fields, because the user may not see them.
    partly: dict[str, list[str]] = field(default_factory=dict)
    # Whether a field that says "do not call" was read for the people at companies.
    no_calls_read: bool = False

    def __post_init__(self) -> None:
        if self.mapping is None:
            self.mapping = fieldmap.default(self.crm)

    @property
    def fields(self) -> fieldmap.Mapping_:
        return self.mapping or fieldmap.default(self.crm)  # set in __post_init__

    def returned(self, obj: str) -> int:
        return sum(n for k, n in self.counts.items() if k.split(":", 1)[0] == obj)

    def saw(self, obj: str, modified: Any) -> None:
        """Note a record's last-modified time. ISO-8601 UTC text compares correctly as text."""
        ts = timestamp(modified)
        if ts is not None and ts > self.newest.get(obj, ""):
            self.newest[obj] = ts

    def exclude_contacts(self, excluded: set[str] | frozenset[str]) -> None:
        """Apply local erasures before loading each page, keeping the import totals accurate."""
        contacts = self.tables["contacts"]
        kept = [r for r in contacts if r["email_hash"] not in excluded]
        if removed := len(contacts) - len(kept):
            self.tables["contacts"] = kept
            self.counts["contacts:loaded"] -= removed
            self.counts["contacts:skipped:erased"] += removed
        self.tables["leads"] = [r for r in self.tables["leads"] if r["email_hash"] not in excluded]

    def blank(self, table: str, name: str, key: str) -> None:
        """Note that record `key`'s `name` value could not be read and was left empty."""
        where = f"{table}.{name}"
        self.blanked[where] += 1
        ids = self.blanked_ids.setdefault(where, [])
        if len(ids) < BLANKED_IDS_KEPT:
            ids.append(f"{self.crm}:{key}")

    def take(self) -> dict[str, list[dict[str, Any]]]:
        """The rows waiting to be written, leaving none behind. Counts, ids and `newest` are kept."""
        out, self.tables = self.tables, {t: [] for t in TABLES}
        return out

    def added(self) -> None:
        if self.sink is not None and sum(map(len, self.tables.values())) >= self.flush_every:
            self.sink(self)


@dataclass(frozen=True)
class Recipient:
    """A contact's address as the CRM holds it now, for the one send that needs it: never stored or logged. The rest is
    read only for a list a person calls from (`people`), where `email` may be ""."""

    email: str
    opted_out: bool  # opted out of email in the CRM
    name: str = ""
    first: str = ""
    phone: str = ""
    no_call: bool = False


def read_only_client(
    system: str, base_url: str, operations: Mapping[str, str], token: str, *, transport: Transport,
    audit: guard.AuditSink, monitor: Monitor, sleep: Callable[[float], None] = time.sleep,
) -> Client:
    """A Client whose policy has reads only, each bound to its URL prefix. There is no approver, so even a write
    someone declared later would be refused. The only reads that may go as POST are HubSpot's searches,
    association lookups and the question what a key may do, which its API takes only as POST (GG8, listed in
    writes.toml); every other read sent as POST is denied (GG4)."""
    if not token.strip():
        raise ImportFailed("no_token", f"{system}: no token given")
    policy = guard.Policy(reads={system: frozenset(operations)},
                          targets={f"{system}.{op}": base_url.rstrip("/") + path for op, path in operations.items()},
                          post_reads={"hubspot": frozenset({"search_companies", "search_contacts", "search_deals",
                                                            "links_contacts", "links_deals",
                                                            "key_scopes"})})  # fmt: skip
    # More patient than Client's default: HubSpot's limit is a rolling 10 s window, often with no Retry-After.
    return Client(system, base_url, policy, transport=transport, audit=audit, monitor=monitor, sleep=sleep,
                  attempts=6, backoff=guard.Backoff(base=2.0, max_delay=30.0),
                  headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})  # fmt: skip


def sign_in_client(base_url: str, token_path: str, *, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
                   sleep: Callable[[float], None] = time.sleep) -> Client:  # fmt: skip
    """A Client for one thing: asking the CRM's own token endpoint for an access token. That endpoint takes only
    POST and changes nothing, so it is a declared POST read (GG8, listed in writes.toml). Nothing else is declared."""
    policy = guard.Policy(reads={"salesforce-signin": frozenset({"token"})},
                          targets={"salesforce-signin.token": base_url + token_path},
                          post_reads={"salesforce-signin": frozenset({"token"})})  # fmt: skip
    return Client("salesforce-signin", base_url, policy, transport=transport, audit=audit, monitor=monitor,
                  attempts=3, sleep=sleep, headers={"Accept": "application/json"})  # fmt: skip


def get_json(client: Client, operation: str, path: str, params: Mapping[str, str] | None, where: str, *,
             body: Mapping[str, Any] | None = None, reauth: Callable[[], bool] | None = None) -> Any:  # fmt: skip
    """One page (GET, or POST with `body` for a search). A refused token or a reply that isn't JSON ends the run
    with a message that names only `where`. On an expired token, `reauth` may sign in again once (it returns True
    when it did) and the page is asked for again."""
    try:
        try:
            resp = client.call(operation, "POST" if body is not None else "GET", path, params=params, body=body)
        except CallFailed as err:
            if reauth is None or not expired(err) or not reauth():
                raise
            resp = client.call(operation, "POST" if body is not None else "GET", path, params=params, body=body)
    except CallFailed as err:
        raise refusal(err, where) from None  # from None: the chained error could carry the URL
    try:
        return resp.json()
    except ValueError:
        raise ImportFailed("not_json", f"{where}: reply is not JSON") from None


def refusal(err: CallFailed, where: str) -> ImportFailed:
    fallback = {401: "token expired or invalid", 403: "token refused"}.get(err.status, err.reason)
    code = error_code(err.body)
    return ImportFailed("refused", f"{where}: {ERROR_CODES.get(code or '', fallback)}", code)


def expired(err: CallFailed) -> bool:
    return err.status == 401 or error_code(err.body) == "INVALID_SESSION_ID"


def error_code(body: bytes) -> str | None:
    """HubSpot's `category` or Salesforce's first `errorCode`, or None."""
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if isinstance(data, list) and data:
        data = data[0]
    return text(dig(data, "category")) or text(dig(data, "errorCode"))


def pages(fetch: Callable[[str | None, int], tuple[list[Any], str | None]], where: str,
          max_pages: int = MAX_PAGES) -> Iterator[Any]:  # fmt: skip
    """Records from every page. `fetch(cursor, page)` returns one page's records and the next cursor (None at the
    end). A cursor seen before, or more than `max_pages` pages, is an error, so a broken cursor can't loop."""
    cursor: str | None = None
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        records, cursor = fetch(cursor, page)
        yield from records
        if cursor is None:
            return
        if cursor in seen:
            raise ImportFailed("cursor_repeats", f"{where} page {page}: the next-page cursor repeats")
        seen.add(cursor)
    raise ImportFailed("too_many_pages", f"{where}: more than {max_pages} pages")


def dig(value: Any, *keys: str) -> Any:
    """`value[k1][k2]...`, or None as soon as a level is missing or not a mapping (CRM replies are untrusted)."""
    for k in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(k)
    return value


def obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def text(value: Any) -> str | None:
    """A trimmed string, or None for missing or blank."""
    if value is None or isinstance(value, dict | list):
        return None
    out = str(value).strip()
    return out or None


def whole(value: Any) -> int | None:
    """An integer from a number or numeric string ("12", "12.0", 12.5 -> 12), else None, also for one too large
    to store."""
    if isinstance(value, bool):
        return None
    raw = str(value).strip()
    try:
        out = int(raw) if raw.lstrip("+-").isdigit() else int(float(raw))  # exact for whole numbers
    except (ValueError, OverflowError):
        return None
    return out if out in INT_RANGE else None


def domain(value: Any) -> str:
    """Lower-case host from a domain or website ("https://www.Acme.com/about" -> "acme.com"), with no trailing dot
    and an international name in its `xn--` form; "" if none."""
    raw = text(value)
    if raw is None:
        return ""
    try:
        host = urlsplit(raw if "//" in raw else "//" + raw).hostname or ""
    except ValueError:  # "http://[broken": not a host
        return ""
    return dedupe.ascii_host(host).removeprefix("www.")


def own_site(value: Any) -> str:
    """A company website's host, or "" for webmail or a site many businesses share."""
    host = domain(value)
    base = dedupe.base_domain(host)
    return host if base and base not in SHARED_SITES else ""


def links(value: Any) -> list[str]:
    """The host of every link in a cell ("https://a.example/x; b.example"). Words that are no link ("Web form") give
    none; something that starts like a link and can't be read gives ""."""
    parts = re.split(r"[\s,;|<>()\"]+", text(value) or "")
    return [host for p in parts for host in [domain(p.rstrip("."))]
            if re.search(r"[^.]\.[a-z][a-z0-9-]+\Z", host) or re.match(r"https?:", p, re.IGNORECASE)]  # fmt: skip


def unproven(own: Iterable[Any], source: Any, confirmed: Any) -> bool:
    """Whether a signal was read on a page that may be about another company with the same name: a link that is on
    neither one of the company's `own` sites nor a site a person `confirmed`. A name is no proof, and the page itself is
    never read. A source with no link in it can't be checked, so it counts as before."""
    known = {dedupe.base_domain(h) for h in (*own, *links(confirmed))} - {None}
    return any(dedupe.base_domain(host) not in known for host in links(source))


def unchecked(fields: fieldmap.Mapping_, record: Mapping[str, Any]) -> Collection[str]:
    """The signal kinds to leave out for one CRM account: its one source field speaks for all of them."""
    fails = unproven([own_site(fields.pick(record, "domain"))], fields.pick(record, "signal_source"),
                     fields.pick(record, "signal_confirmed"))  # fmt: skip
    return fieldmap.SIGNALS if fails else ()


def timestamp(value: Any) -> str | None:
    """ISO-8601 UTC text (`2026-11-29T12:00:00Z`) from an ISO timestamp or a bare date; None if unreadable.
    A timestamp with no zone is taken as UTC, as both CRMs document their API times."""
    raw = text(value)
    if raw is None or not ISO_DATE.match(raw):  # a bare number (epoch milliseconds) would read as a year
        return None
    try:
        ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        ts = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
    except (ValueError, OverflowError):  # OverflowError: a zone offset pushes year 1 or 9999 out of range
        return None
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def hashed_email(value: Any) -> str | None:
    raw = text(value)
    return email_hash(raw) if raw and "@" in raw else None


def segment(imp: Import, industry: Any) -> str | None:
    """`vertical=<name>` when the mapping names the industry's segment, else `industry=<value>`; the segment row is
    added the first time it is seen (accounts.segment_id is a foreign key)."""
    raw = text(industry)
    if raw is None:
        return None
    vertical = imp.fields.segments.get(raw)
    sid, name, rules = ((f"vertical={vertical}", vertical, {"vertical": vertical}) if vertical
                        else (f"industry={raw.lower()}", raw, {"industry": raw}))  # fmt: skip
    if ("segments", sid) not in imp.ids:
        imp.ids.add(("segments", sid))
        imp.tables["segments"].append({"segment_id": sid, "name": name, "rules": json.dumps(rules), "version": 1})
    return sid


def yes(value: Any) -> bool:
    """Both CRMs send booleans, HubSpot as "true"/"false" strings."""
    return value is True or str(value).strip().lower() == "true"


refused = fieldmap.refused


def outcome(closed: Any, won: Any) -> str | None:
    """"won", "lost" or None (still open)."""
    return ("won" if yes(won) else "lost") if yes(closed) or yes(won) else None


def _read(imp: Import, table: str, name: str, key: str, value: Any, read: Callable[[Any], Any]) -> Any:
    """`read(value)`; a value that is present but reads as empty is noted on the import (`Import.blank`)."""
    out = read(value)
    if not out and out != 0 and text(value) is not None:
        imp.blank(table, name, key)
    return out


def _activity(imp: Import, table: str, key: str, value: Any, name: str = "last_activity_at") -> str | None:
    """An activity date; UNREADABLE when there is one that can't be read, so it never passes for no activity."""
    found: str | None = _read(imp, table, name, key, value, timestamp)
    return found or (UNREADABLE if text(value) else None)


def _first(imp: Import, table: str, key: str) -> bool:
    """True the first time a record id is seen; a repeat is counted as `skipped:duplicate_id`."""
    if (table, key) in imp.ids:
        imp.counts[f"{table}:skipped:duplicate_id"] += 1
        return False
    imp.ids.add((table, key))
    return True


def owner_id(imp: Import, owner: Any) -> str | None:
    return f"{imp.crm}:owner:{found}" if (found := text(owner)) else None


def add_account(imp: Import, rid: Any, *, name: Any, website: Any, industry: Any, employees: Any, region: Any,
                owner: Any, signals: Mapping[str, Any] | None = None,
                unproven_kinds: Collection[str] = (), activity: Any = None) -> None:  # fmt: skip
    """`signals`: each signal kind's date from the mapped fields (`Mapping_.signals`). A date that can't be read is
    counted as `signals:skipped:bad_date`, never guessed. `unproven_kinds`: those whose source fails `unproven`; they
    are left out, counted, and their company named for a person to check."""
    if (key := text(rid)) is None:
        imp.counts["accounts:skipped:no_id"] += 1
        return
    if not _first(imp, "accounts", key):
        return
    account_id = f"{imp.crm}:{key}"
    imp.tables["accounts"].append({
        "account_id": account_id, "domain": _read(imp, "accounts", "domain", key, website, domain),
        "name": text(name) or "", "segment_id": segment(imp, industry),
        "employees": _read(imp, "accounts", "employees", key, employees, whole), "region": text(region),
        "owner_id": owner_id(imp, owner),
        "source_ids": json.dumps({"crm": f"{imp.crm}:{key}"}), "merged_into": None, "deleted_in_crm_at": None,
        "last_activity_at": _activity(imp, "accounts", key, activity),
    })  # fmt: skip
    imp.counts["accounts:loaded"] += 1
    for kind, value in (signals or {}).items():
        if value is None:
            continue
        seen = timestamp(value)
        if seen is None or seen > (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"):
            imp.counts["signals:skipped:bad_date"] += 1
            continue
        if kind in unproven_kinds:
            imp.counts["signals:skipped:source_not_checked"] += 1
            if account_id not in imp.unproven_ids and len(imp.unproven_ids) < BLANKED_IDS_KEPT:
                imp.unproven_ids.append(account_id)
            continue
        imp.tables["signals"].append({"signal_id": f"{imp.crm}:{key}:{kind}", "account_id": account_id,
                                      "kind": kind, "strength": SIGNAL_STRENGTH, "seen_at": seen,
                                      "source": f"{imp.crm}:{fieldmap.SIGNALS[kind]}"})  # fmt: skip
        imp.counts["signals:loaded"] += 1
    imp.added()


def add_contact(imp: Import, rid: Any, *, account: Any, email: Any, role: Any, verified: Any = None) -> None:
    """A contact with no usable email is skipped: the warehouse keeps contacts only as an email hash. `verified`
    (the mapped `verified_at`) fills `last_verified_at`; unreadable or missing, it stays empty, which outbound's
    list check treats as never verified. A machine's address (`no-reply@`) is no person, so it is skipped too."""
    key, digest, acc = text(rid), hashed_email(email), text(account)
    if key is None or digest is None:
        imp.counts[f"contacts:skipped:{'no_id' if key is None else 'no_email'}"] += 1
        return
    if plausible.machine_address(str(email)):
        imp.counts["contacts:skipped:no_reply_address"] += 1
        return
    if plausible.placeholder_address(str(email)):
        imp.counts["contacts:skipped:placeholder_address"] += 1
        return
    if not _first(imp, "contacts", key):
        return
    if imp.sink is None and (base := dedupe.base_domain(str(email))):
        imp.mail[f"{imp.crm}:{key}"] = base
    # An unlinked contact keeps an empty account_id, so the referential check counts it instead of it vanishing.
    imp.tables["contacts"].append({"contact_id": f"{imp.crm}:{key}", "account_id": f"{imp.crm}:{acc}" if acc else "",
                                   "role": text(role), "seniority": None, "email_hash": digest,
                                   "last_verified_at": _read(imp, "contacts", "last_verified_at", key, verified,
                                                             timestamp),
                                   "deleted_in_crm_at": None})  # fmt: skip
    imp.counts["contacts:loaded"] += 1
    imp.added()


def add_deal(imp: Import, rid: Any, *, account: Any, stage: Any, amount: Any, created: Any, closed: Any,
             is_closed: Any, is_won: Any, loss_reason: Any, undated: bool = False, owner: Any = None,
             activity: Any = None, next_activity: Any = None, open_task: bool | None = None,
             overdue_task: bool | None = None, currency: Any = None) -> None:  # fmt: skip
    """`undated` keeps a deal with no created date (a spreadsheet often has none) with that field empty, because a
    dropped deal would make a customer look like a prospect. A CRM always has the date, so there it is skipped."""
    key, created_at, acc = text(rid), timestamp(created), text(account)
    if created_at is None and undated and key is not None:
        created_at = _read(imp, "opportunities", "created_at", key, created, timestamp) or ""
    if key is None or created_at is None:
        imp.counts[f"opportunities:skipped:{'no_id' if key is None else 'no_created_at'}"] += 1
        return
    if not _first(imp, "opportunities", key):
        return
    result = outcome(is_closed, is_won)
    # Closed deals take the warehouse's "closed" stage, which outbound reads; an open deal keeps the CRM's stage.
    # closed_at only for closed deals: on an open one, both CRMs' close date is the forecast.
    imp.tables["opportunities"].append({
        "opp_id": f"{imp.crm}:{key}", "account_id": f"{imp.crm}:{acc}" if acc else "",
        "stage": "closed" if result else imp.fields.stages.get(text(stage) or "", text(stage) or ""),
        "amount": _read(imp, "opportunities", "amount", key, amount, whole), "created_at": created_at,
        "closed_at": _read(imp, "opportunities", "closed_at", key, closed, timestamp) if result else None,
        "outcome": result, "loss_reason": text(loss_reason) if result == "lost" else None, "first_touch_id": None,
        "deleted_in_crm_at": None, "owner_id": owner_id(imp, owner),
        "last_activity_at": _activity(imp, "opportunities", key, activity),
        "next_activity_at": _activity(imp, "opportunities", key, next_activity, "next_activity_at"),
        "has_open_task": None if open_task is None else int(open_task),
        "has_overdue_task": None if overdue_task is None else int(overdue_task),
        "expected_close_at": None if result else timestamp(closed), "currency": (text(currency) or "").upper() or None,
    })  # fmt: skip
    imp.counts["opportunities:loaded"] += 1
    imp.added()


def add_lead(imp: Import, rid: Any, *, account: Any, email: Any, phones: Iterable[Any], created: Any, lead: bool = True,
             company: Any = None, role: Any = None, status: Any = None, owner: Any = None, activity: Any = None,
             next_activity: Any = None, do_not_call: bool = False, email_opt_out: bool = False,
             moved_on: bool = False, pages: Iterable[str] = ()) -> None:  # fmt: skip
    """Someone who may be a lead nobody followed up with (`gtm_stack.revenue`), and what they said about being called.
    One with no phone number and no address anybody reads can't be followed up with, so it isn't kept. One with no
    create date can't be shown to have waited, and a Salesforce contact (`lead` False) is no lead: those are kept only
    for what they said. A phone number is kept only as a hash, like an address, to match people who
    asked not to be called."""
    key, made, digest, acc = text(rid), timestamp(created), hashed_email(email), text(account)
    if digest and (plausible.machine_address(str(email)) or plausible.placeholder_address(str(email))):
        digest = None
    numbers = sorted({person_ids.digest(("phone", k)) for p in phones for k in person_ids.phone_keys(text(p) or "")})
    if key is None or not (digest or numbers):
        if lead:
            imp.counts[f"leads:skipped:{'no_id' if key is None else 'no_way_to_reach'}"] += 1
        return
    if not _first(imp, "leads", key):
        return
    imp.tables["leads"].append({
        "lead_id": f"{imp.crm}:{key}", "is_lead": int(lead and made is not None),
        "account_id": f"{imp.crm}:{acc}" if acc else "", "company": text(company),
        "role": text(role), "status": text(status), "owner_id": owner_id(imp, owner), "created_at": made or "",
        "last_activity_at": _activity(imp, "leads", key, activity),
        "next_activity_at": _activity(imp, "leads", key, next_activity, "next_activity_at"),
        "email_hash": digest, "phone_ids": ",".join(numbers),
        "page_ids": ",".join(sorted(person_ids.digest(("linkedin", p)) for p in pages)),
        "do_not_call": int(do_not_call), "email_opt_out": int(email_opt_out), "moved_on": int(moved_on),
        "deleted_in_crm_at": None,
    })  # fmt: skip
    if lead:
        imp.counts["leads:loaded" if made else "leads:skipped:no_create_date"] += 1
    imp.added()


def mark_read(conn: Any, imp: Import, at: datetime, *, whole: bool = True) -> None:
    """Note when a CRM was read, whether that covered "do not call", and what the user may not see, for whoever works
    from the copy (`crm_reads`). A run that is not `whole` read only what changed, so what an earlier one missed is
    still missing. The caller commits."""
    calls = imp.no_calls_read
    gaps: dict[str, list[str]] = {**imp.partly, **{t: [] for t in imp.unread}}
    before = conn.execute("SELECT no_calls_read, not_read FROM crm_reads WHERE crm = ?", (imp.crm,)).fetchone()
    said: str | None = ""
    if before is not None and not whole:
        calls, said = calls and bool(before[0]), before[1]
        for t, fields in json.loads(said or "{}").items():
            gaps[t] = sorted({*fields, *gaps[t]}) if fields and gaps.get(t) else fields if t not in gaps else []
    conn.execute("INSERT INTO crm_reads (crm, at, no_calls_read, not_read) VALUES (?, ?, ?, ?) ON CONFLICT (crm) DO "
                 "UPDATE SET at = excluded.at, no_calls_read = excluded.no_calls_read, not_read = excluded.not_read",
                 (imp.crm, at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), int(calls),
                  None if said is None else json.dumps(gaps, sort_keys=True)))  # fmt: skip


def load(conn: Any, imp: Import) -> dict[str, int]:
    """Load an import into a migrated warehouse, segments first (accounts point at them), each table all or nothing."""
    return {t: warehouse.load(conn, t, imp.tables[t]) for t in TABLES}
