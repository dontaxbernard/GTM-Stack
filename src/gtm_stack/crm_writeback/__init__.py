"""Write scores, owners and enrichment back to the business's own CRM: off until enabled, previewed, allow-listed,
applied once, journaled and undoable. Design: docs/designs/09-crm-writeback.md.

    preview   read the changes and the CRM's current values; store a `planned` row only where a value really
              changes. Nothing is sent.
    apply     send only a stored preview's rows, after a person's typed yes, re-reading each batch first; a field
              someone changed since the preview is left alone. Each row is journaled before its batch is sent.
    undo      a new preview that puts each written field back, where the CRM still holds what was written.

Each CRM (`hubspot`, `salesforce`) is a `connections.Provider` of kind `crm_write` plus an `Adapter` here. Every
call goes through `core.client.Client`, so the guard asks a person for every write (GG6). Values are the business's
own CRM data on its own machine: they are stored in the journal and shown in the preview, never logged or audited.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import sys
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Protocol

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import CallFailed, Client, Response
from gtm_stack.crm import mapping as fieldmap

OBJECTS = ("accounts", "contacts", "opportunities")
DEFAULT_MAX = 100
MAX_RECORDS = 1_000  # planned fields a preview may hold, whatever the setting says
PREVIEW_HOURS = 24
MAX_TEXT = 1_000
MAX_ADDS = 100_000  # records one load may add or change; loading is off until `max_adds` is set
ALL = sys.maxsize  # `max_merges=all`: one cleanup merges every pair with a yes
# Contact details are never written, whatever the allow-list says (lower-case parts of a field name).
CONTACT_WORDS = ("email", "phone", "mobile", "fax", "linkedin", "address", "street", "zip", "postal")
# The one exception, for a cleanup alone: a business may list its phone fields (setting `phones`).
PHONE = re.compile(r"phone|mobile|fax|(?<![a-z])cell(?![a-z])")
# Each CRM's record-keeping fields, which no allow-list may name (compared in lower case).
SYSTEM_FIELDS = frozenset({"hs_object_id", "createdate", "lastmodifieddate", "hs_lastmodifieddate", "id",
                           "createddate", "systemmodstamp", "isdeleted"})  # fmt: skip
CODE = re.compile(r"[A-Z][A-Z0-9_]{0,59}")  # an error code worth keeping; anything else is reduced to its status
RUN_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{6}")
FORMULA_START = ("=", "+", "-", "@")
DATE = re.compile(r"\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])(T[0-9:.]{5,12}(Z|[+-]\d{2}:?\d{2}))?|\d{10,13}")
# shortcut: a guess on the long side; set it from the first live test CRM.
SETTLE_MINUTES = 10  # how long after a lost answer a call may still land: before that, nobody calls it failed
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
# Status of each journaled field; see the module docstring and the spec for the allowed moves.
STATUSES = ("planned", "sending", "written", "failed", "skipped_changed", "undone")
# Why a change was left out of a preview; any of these blocks `apply`.
DROPPED = ("not_allowed", "bad_id", "bad_value", "bad_owner")


class WritebackError(RuntimeError):
    """A preview, apply or undo was refused as a whole. The message names fields and counts, never a value."""


@dataclass(frozen=True)
class Field:
    """A CRM field as its schema describes it. `kind`: text, number, bool, date, option or other."""

    name: str
    kind: str
    writable: bool
    contact: bool = False
    options: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Change:
    object: str
    record_id: str  # the warehouse id, such as hubspot:123
    field: str
    value: Any
    was: str | None = None  # what the person saw there ("" for empty): the change is dropped if it is no longer so
    name: str = ""  # whose record it is, for the files a person reads
    why: str = ""  # where the value comes from, for whoever approves it
    sure: bool = True  # False for a guess of ours or a value someone typed: the approver is told to check it


class Unknown(Exception):
    """A batch may or may not have landed (a timeout, retries ran out): its rows stay `sending`."""


class Adapter(Protocol):
    """One CRM's calls. `rid` is the CRM's own record id (the warehouse id without its `<crm>:` prefix)."""

    crm: str
    batch: int
    owner_fields: frozenset[str]
    merges: Mapping[str, str]  # the kinds of record this CRM can merge, each with the write that does it

    def valid_id(self, rid: str) -> bool: ...

    def account(self, client: Client, settings: Mapping[str, str]) -> str: ...

    def schema(self, client: Client, obj: str, names: Sequence[str]) -> dict[str, Field]: ...

    def read(self, client: Client, obj: str, rids: Sequence[str], names: Sequence[str]) -> dict[str, dict[str, Any]]:
        ...

    def active_owners(self, client: Client, ids: Sequence[str]) -> set[str]: ...

    def update(self, client: Client, obj: str, rows: Mapping[str, Mapping[str, str | None]],
               fields: Mapping[str, Field]) -> dict[str, str | None]:  # fmt: skip
        """Per record: None when written, else the CRM's error code. A record missing from the answer is unknown.
        Raises CallFailed when the whole batch was refused, `Unknown` when it may have landed."""
        ...


ADAPTERS: dict[str, Adapter] = {}


def provider_name(crm: str) -> str:
    return f"{crm}-write"


# --- settings ------------------------------------------------------------------------------------------------------


def _named(settings: Mapping[str, str], key: str, crm: str, check: Callable[[str, str], None],
           ) -> dict[str, tuple[str, ...]]:  # fmt: skip
    """The fields a setting names, by kind of record. `check` refuses one that may not be there."""
    out: dict[str, tuple[str, ...]] = {}
    for part in (p.strip() for p in settings.get(key, "").split(";")):
        if not part:
            continue
        obj, sep, names = part.partition(":")
        obj = obj.strip()
        if not sep or obj not in OBJECTS or obj in out:
            raise ig.IntegrationError(f"{key}: name each of {', '.join(OBJECTS)} once, as object:field,field")
        found = tuple(n.strip() for n in names.split(",") if n.strip())
        for name in found:
            if not fieldmap.NAMES[crm].fullmatch(name):
                raise ig.IntegrationError(f"{key}: {obj} field {name!r} is not a valid {crm} field name")
            check(obj, name)
        if not found or len(set(found)) != len(found):
            raise ig.IntegrationError(f"{key}: {obj} needs at least one field, each named once")
        out[obj] = found
    return out


def allowed(settings: Mapping[str, str], crm: str) -> dict[str, tuple[str, ...]]:
    """The allow-list from setting `fields`: `accounts:gtm_score,hubspot_owner_id;contacts:gtm_lead_score`."""

    def check(obj: str, name: str) -> None:
        if name.lower() in SYSTEM_FIELDS or any(w in name.lower() for w in CONTACT_WORDS):
            raise ig.IntegrationError(f"fields: {obj}.{name} is a contact detail or record-keeping field, "
                                      "which write-back never writes")  # fmt: skip

    out = _named(settings, "fields", crm, check)
    if not out:
        raise ig.IntegrationError("fields: name the fields GTM Stack may write, such as accounts:gtm_score")
    return out


def phones(settings: Mapping[str, str], crm: str) -> dict[str, tuple[str, ...]]:
    """The phone fields a cleanup may write the same number into in the usual style, from setting `phones`:
    `contacts:phone,mobilephone`. Not set means none. Nothing but a cleanup ever writes them."""

    def check(obj: str, name: str) -> None:
        others = [w for w in CONTACT_WORDS if not PHONE.fullmatch(w)]
        if not PHONE.search(name.lower()) or any(w in name.lower() for w in others):
            raise ig.IntegrationError(f"phones: {obj}.{name} is not a phone field")

    return _named(settings, "phones", crm, check)


def cleaned(settings: Mapping[str, str], crm: str) -> dict[str, tuple[str, ...]]:
    """All the fields a cleanup may write: the allow-list, then the phone fields."""
    both = allowed(settings, crm), phones(settings, crm)
    return {o: names for o in OBJECTS if (names := (*both[0].get(o, ()), *both[1].get(o, ())))}


def max_fixes(settings: Mapping[str, str]) -> int:
    """How many fields one cleanup may correct: `all` the approved ones, or a number. Not set means `max_records`."""
    raw = settings.get("max_fixes")
    if raw is None:
        return max_records(settings)
    if raw == "all":
        return ALL
    if not (raw.isascii() and raw.isdigit() and len(raw) < 10 and int(raw)):
        raise ig.IntegrationError("max_fixes must be all, or a whole number of 1 or more")
    return int(raw)


def max_records(settings: Mapping[str, str]) -> int:
    raw = settings.get("max_records", str(DEFAULT_MAX))
    if not (raw.isascii() and raw.isdigit() and 1 <= int(raw) <= MAX_RECORDS):
        raise ig.IntegrationError(f"max_records must be a whole number from 1 to {MAX_RECORDS}")
    return int(raw)


def max_merges(settings: Mapping[str, str]) -> int:
    """How many pairs one cleanup may merge: `all` of them, or as many as the business says. Not set means none: a
    merge can't be undone, so it is asked for."""
    raw = settings.get("max_merges", "0")
    if raw == "all":
        return ALL
    if not (raw.isascii() and raw.isdigit() and len(raw) < 10):
        raise ig.IntegrationError("max_merges must be all, or a whole number (0 turns merging off)")
    return int(raw)


def max_adds(settings: Mapping[str, str]) -> int:
    """How many records one load of a file may add or change. Not set means none: loading has a switch of its own."""
    raw = settings.get("max_adds", "0")
    if not (raw.isascii() and raw.isdigit() and int(raw) <= MAX_ADDS):
        raise ig.IntegrationError(f"max_adds must be a whole number from 0 to {MAX_ADDS}")
    return int(raw)


def merge_records(settings: Mapping[str, str], able: Iterable[str]) -> tuple[str, ...]:
    """The kinds of record a cleanup looks for duplicates of (setting `merge_records`): all this CRM can merge, unless
    the business names fewer, such as for a key that may not read its contacts."""
    able = tuple(able)
    said = tuple(x.strip() for x in settings.get("merge_records", ",".join(able)).split(","))
    if len(set(said)) != len(said) or not set(said) <= set(able):
        raise ig.IntegrationError(f"merge_records: name each of {', '.join(able)} at most once, with commas between")
    return tuple(x for x in able if x in said)


def check_settings(crm: str) -> Callable[[Mapping[str, str]], None]:
    def check(s: Mapping[str, str]) -> None:
        listed = allowed(s, crm)
        cleaned(s, crm)
        max_records(s)
        max_fixes(s)
        max_merges(s)
        max_adds(s)
        merge_records(s, ADAPTERS[crm].merges)
        for key in ("score_field", "owner_field"):
            if key in s and s[key] not in listed.get("accounts", ()):
                raise ig.IntegrationError(f"{key} must also be on the accounts allow-list (fields)")

    return check


def digest(c: ig.Connection) -> str:
    """Changes when the allow-list, the limits or the credentials' references change: a preview made under other
    settings can't be applied."""
    blob = json.dumps({"s": dict(c.settings), "r": dict(c.secret_refs)}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def connection(conn: sqlite3.Connection, tenant: str, crm: str, *, undo: bool = False) -> ig.Connection:
    """The business's write-back connection, if it is on. An undo needs only a passing test: turning write-back
    off is the first move after a bad run, and it must not block putting things back."""
    c = ig.get(conn, tenant, provider_name(crm))
    if undo and c.status == "ok":
        return c
    if not c.enabled:
        raise WritebackError(f"write-back to {crm} is off for {tenant}: test it and turn it on first "
                             "(docs/runbook.md, CRM write-back)")  # fmt: skip
    return c


def check_schema(fields: Mapping[str, Field], names: Iterable[str], obj: str, *, contact: bool = False,
                 numbers: Collection[str] = ()) -> None:  # fmt: skip
    """`contact` lets contact details through: for a load the approver ticked them for, and for undoing one. `numbers`
    are the phone fields a cleanup may write."""
    for name in names:
        f = fields.get(name)
        if f is None:
            raise WritebackError(f"{obj}.{name} does not exist in the CRM")
        if not f.writable:
            raise WritebackError(f"{obj}.{name} is read-only or calculated in the CRM")
        if name in numbers and f.kind not in ("text", "other"):  # `Do_Not_Phone__c` is a yes or no
            raise WritebackError(f"{obj}.{name} does not hold a phone number")
        if f.contact and not contact and name not in numbers:
            raise WritebackError(f"{obj}.{name} holds contact details, which write-back never writes")


def test(adapter: Adapter) -> Callable[[Client, Mapping[str, str], Mapping[str, str]], str]:
    """The provider's harmless read: the account, and every allow-listed field exists and is writable."""

    def run(client: Client, secrets: Mapping[str, str], settings: Mapping[str, str]) -> str:
        listed, numbers = cleaned(settings, adapter.crm), phones(settings, adapter.crm)
        try:
            account = adapter.account(client, settings)
            for obj, names in listed.items():
                check_schema(adapter.schema(client, obj, names), names, obj, numbers=numbers.get(obj, ()))
        except WritebackError as err:
            raise ig.IntegrationError(str(err)) from None
        return f"account {account}: {sum(map(len, listed.values()))} fields writable"

    return run


# --- values --------------------------------------------------------------------------------------------------------


def number(value: Any) -> str | None:
    """Canonical text for a number (`42`, `42.0` and "42" -> "42"; "4.50" -> "4.5"), or None if it isn't one."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        d = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    return str(int(d)) if d == d.to_integral_value() else format(d.normalize(), "f")


def canonical(value: Any, f: Field) -> str | None:
    """A CRM value in one text form, for comparing: empty is None, booleans true/false, numbers as `number`."""
    if value is None or value == "":
        return None
    if f.kind == "bool" and (isinstance(value, bool) or str(value).lower() in ("true", "false")):
        return str(value).lower()
    if f.kind == "number" and (n := number(value)) is not None:
        return n
    return str(value)


def check_value(value: Any, f: Field) -> str | None:
    """The canonical text of a value GTM Stack wants to write, or ValueError naming why it can't be written."""
    if value is None or value == "":
        return None
    if not isinstance(value, str | int | float | bool):
        raise ValueError("not text, a number or true/false")
    if f.kind == "number":
        if (n := number(value)) is None:
            raise ValueError("not a number")
        return n
    if f.kind == "bool":
        if not (isinstance(value, bool) or str(value).lower() in ("true", "false")):
            raise ValueError("not true/false")
        return str(value).lower()
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("not a finite number")
    text = str(value).lower() if isinstance(value, bool) else str(value)
    if len(text) > MAX_TEXT or CONTROL.search(text):
        raise ValueError("too long or has control characters")
    if text.startswith(FORMULA_START) and number(text) is None:
        raise ValueError("starts like a spreadsheet formula")
    if f.kind == "date" and not DATE.fullmatch(text):  # a spreadsheet rewrites dates its own way
        raise ValueError("not a date written like 2026-12-31")
    if f.kind == "option" and text not in f.options:
        some = ", ".join(sorted(f.options)[:12])
        raise ValueError(f"not one of the field's values, such as {some}")
    return text


# --- the journal ---------------------------------------------------------------------------------------------------


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def shown(value: Any) -> str | None:
    """A CRM value as text, for a file a person reads."""
    return None if value is None or value == "" else str(value)


def reply(resp: Response) -> Any:
    """The JSON answer to a read. A 200 can still carry a proxy's web page: refused, never a traceback."""
    try:
        return resp.json()
    except ValueError:
        raise WritebackError("the CRM's answer to a read was not JSON") from None


def new_run_id(at: datetime) -> str:
    return f"{at:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"


@dataclass
class Preview:
    run_id: str
    crm: str
    kind: str
    rows: list[dict[str, Any]]
    counts: Counter[str] = field(default_factory=Counter)
    named: list[tuple[str, str, str, str]] = field(default_factory=list)  # object, record id, field, why it is left out

    @property
    def dropped(self) -> int:
        return sum(self.counts[k] for k in DROPPED)


def run(conn: sqlite3.Connection, tenant: str, run_id: str) -> dict[str, Any]:
    if not RUN_ID.fullmatch(run_id):
        raise WritebackError("a run id looks like 20261219T120000Z-1a2b3c")
    row = conn.execute("SELECT * FROM crm_write_runs WHERE tenant = ? AND run_id = ?", (tenant, run_id)).fetchone()
    if row is None:
        raise WritebackError(f"no write-back run {run_id} for {tenant}")
    return dict(row)


def rows(conn: sqlite3.Connection, tenant: str, run_id: str, *statuses: str) -> list[dict[str, Any]]:
    marks = ", ".join("?" * len(statuses))
    # Only "?" marks are joined into the text; the statuses are bound as parameters.
    sql = ("SELECT object, record_id, field, before, after, status, detail, at FROM crm_writes WHERE tenant = ? AND "
           f"run_id = ? AND status IN ({marks}) ORDER BY object, record_id, field")  # nosec B608
    return [dict(r) for r in conn.execute(sql, (tenant, run_id, *statuses))]


def _store(conn: sqlite3.Connection, tenant: str, c: ig.Connection, p: Preview, account: str, at: datetime,
           undo_of: str | None, also: Callable[[], None] = lambda: None) -> None:  # fmt: skip
    """`also` stores what belongs to the run in the same breath, so a crash never leaves one without the other."""
    with conn:
        conn.execute("INSERT INTO crm_write_runs (tenant, run_id, crm, account, kind, undo_of, made_at, "
                     "settings_sha256, status, dropped, counts) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'previewed', ?, ?)",
                     (tenant, p.run_id, p.crm, account, p.kind, undo_of, stamp(at), digest(c), p.dropped,
                      json.dumps(dict(sorted(p.counts.items())))))  # fmt: skip
        conn.executemany("INSERT INTO crm_writes (tenant, run_id, crm, object, record_id, field, before, after, "
                         "status, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'planned', ?)",
                         [(tenant, p.run_id, p.crm, r["object"], r["record_id"], r["field"], r["before"], r["after"],
                           stamp(at)) for r in p.rows])  # fmt: skip
        ig.log_event(conn, tenant, c.provider.name, "write-back previewed",
                     f"{p.kind} {p.run_id}: {len(p.rows)} planned, {p.dropped} dropped")  # fmt: skip
        also()


def _mark(conn: sqlite3.Connection, tenant: str, run_id: str, obj: str, rid: str, name: str, status: str,
          detail: str | None, at: datetime) -> None:  # fmt: skip
    conn.execute("UPDATE crm_writes SET status = ?, detail = ?, at = ? WHERE tenant = ? AND run_id = ? AND "
                 "object = ? AND record_id = ? AND field = ?",
                 (status, detail, stamp(at), tenant, run_id, obj, rid, name))  # fmt: skip


def _schemas(adapter: Adapter, client: Client, wanted: Mapping[str, Iterable[str]], *,
             contact: bool = False,
             numbers: Mapping[str, Collection[str]] = MappingProxyType({})) -> dict[str, dict[str, Field]]:  # fmt: skip
    out = {}
    for obj, names in wanted.items():
        found = sorted(set(names))
        out[obj] = adapter.schema(client, obj, found)
        check_schema(out[obj], found, obj, contact=contact, numbers=numbers.get(obj, ()))
    return out


def _current(adapter: Adapter, client: Client, obj: str, rids: Sequence[str],
             names: Sequence[str]) -> dict[str, dict[str, Any]]:  # fmt: skip
    out: dict[str, dict[str, Any]] = {}
    for i in range(0, len(rids), adapter.batch):
        out |= adapter.read(client, obj, rids[i:i + adapter.batch], names)
    return out


# --- preview -------------------------------------------------------------------------------------------------------


def preview(conn: sqlite3.Connection, tenant: str, adapter: Adapter, changes: Iterable[Change], *, client: Client,
            now: datetime | None = None, cleanup: bool = False) -> Preview:  # fmt: skip
    """Plan a write-back from `changes`. Stores the run and its planned rows; sends nothing. A `cleanup` has a limit of
    its own, and may write the phone fields the business listed for it."""
    now = now or datetime.now(UTC)
    c = connection(conn, tenant, adapter.crm)
    listed, numbers = allowed(c.settings, adapter.crm), dict[str, tuple[str, ...]]()
    limit, which = max_records(c.settings), "max_records"
    if cleanup:
        listed, numbers = cleaned(c.settings, adapter.crm), phones(c.settings, adapter.crm)
        limit, which = max_fixes(c.settings), "max_fixes" if "max_fixes" in c.settings else which
    p = Preview(new_run_id(now), adapter.crm, "write", [])
    wanted: dict[tuple[str, str, str], Any] = {}
    seen: dict[tuple[str, str, str], str | None] = {}
    prefix = f"{adapter.crm}:"
    for ch in changes:
        if ch.object not in listed or ch.field not in listed[ch.object]:
            p.counts["not_allowed"] += 1
            continue
        rid = ch.record_id.removeprefix(prefix) if isinstance(ch.record_id, str) else ""
        if rid == ch.record_id or not adapter.valid_id(rid):
            p.counts["bad_id"] += 1
            continue
        key = (ch.object, rid, ch.field)
        if key in wanted and wanted[key] != ch.value:
            raise WritebackError(f"two different values given for one {ch.object} record's {ch.field}")
        wanted[key], seen[key] = ch.value, ch.was
    account = adapter.account(client, c.settings)
    schemas = _schemas(adapter, client, {o: [k[2] for k in wanted if k[0] == o] for o in {k[0] for k in wanted}},
                       numbers=numbers)  # fmt: skip
    values: dict[tuple[str, str, str], str | None] = {}
    for key, value in wanted.items():
        try:
            values[key] = check_value(value, schemas[key[0]][key[2]])
        except ValueError as err:
            p.counts["bad_value"] += 1
            p.named.append((*key, str(err)))
    owners_of = _owner_fields(adapter, c)
    owners = {v for (_, _, f), v in values.items() if v and f in owners_of}
    active = adapter.active_owners(client, sorted(owners)) if owners else set()
    for key in [k for k, v in values.items() if k[2] in owners_of and (v is None or v not in active)]:
        del values[key]
        p.counts["bad_owner"] += 1
        p.named.append((*key, "not an active user in the CRM"))
    for obj in OBJECTS:
        mine = {k: v for k, v in values.items() if k[0] == obj}
        if not mine:
            continue
        rids = sorted({k[1] for k in mine})
        current = _current(adapter, client, obj, rids, sorted({k[2] for k in mine}))
        for (_, rid, name), after in sorted(mine.items()):
            if rid not in current:
                p.counts["not_found"] += 1
                continue
            before = canonical(current[rid].get(name), schemas[obj][name])
            was = seen[obj, rid, name]
            if was is not None and canonical(was, schemas[obj][name]) != before and before != after:
                p.counts["changed_since_list"] += 1
                p.named.append((obj, rid, name, "someone changed it after the list was made"))
                continue
            if before == after:
                p.counts["unchanged"] += 1
                continue
            if name in owners_of and before is not None:  # an owner is only given, never taken away
                p.counts["owner_kept"] += 1
                continue
            p.rows.append({"object": obj, "record_id": rid, "field": name, "before": before, "after": after})
    p.counts["planned"] = len(p.rows)
    if len(p.rows) > limit:
        raise WritebackError(f"{len(p.rows)} fields would change, over this business's limit of {limit} (setting "
                             f"{which}): nothing was stored")  # fmt: skip
    _store(conn, tenant, c, p, account, now, None)
    return p


def _owner_fields(adapter: Adapter, c: ig.Connection) -> set[str]:
    return set(adapter.owner_fields) | ({c.settings["owner_field"]} if "owner_field" in c.settings else set())


def undo(conn: sqlite3.Connection, tenant: str, adapter: Adapter, of: str, *, client: Client,
         now: datetime | None = None) -> Preview:  # fmt: skip
    """A preview that puts back each field run `of` wrote, where the CRM still holds what it wrote."""
    now = now or datetime.now(UTC)
    c = connection(conn, tenant, adapter.crm, undo=True)
    old = run(conn, tenant, of)
    # `applying` is a run whose process died: only one run holds the lock, so it can't still be going.
    if old["crm"] != adapter.crm or old["status"] not in ("applied", "stopped", "applying"):
        raise WritebackError(f"run {of} was not applied to {adapter.crm}, so there is nothing to undo")
    account = adapter.account(client, c.settings)
    if account != old["account"]:
        raise WritebackError(f"run {of} wrote to another {adapter.crm} account than this connection reaches")
    p = Preview(new_run_id(now), adapter.crm, "undo", [])
    # Every field the run wrote, even one since taken off the allow-list: undo only puts back what was written.
    keep = rows(conn, tenant, of, "written", "sending")
    # A record merged since is another one now, holding values from both: putting one back could empty a field.
    merged = {(r[0], i) for r in conn.execute(
        "SELECT object, keep_id, merge_id FROM crm_merges WHERE tenant = ? AND crm = ? AND run_id >= ? AND status IN "
        "('merged', 'merged_check', 'sending')", (tenant, adapter.crm, of)) for i in r[1:]}  # fmt: skip
    p.counts["merged_since"] = sum((r["object"], r["record_id"]) in merged for r in keep)
    keep = [r for r in keep if (r["object"], r["record_id"]) not in merged]
    schemas = _schemas(adapter, client, {o: [r["field"] for r in keep if r["object"] == o]
                                         for o in {r["object"] for r in keep}}, contact=True)  # fmt: skip
    for obj in OBJECTS:
        mine = [r for r in keep if r["object"] == obj]
        if not mine:
            continue
        current = _current(adapter, client, obj, sorted({r["record_id"] for r in mine}),
                           sorted({r["field"] for r in mine}))  # fmt: skip
        for r in mine:
            now_value = canonical(current.get(r["record_id"], {}).get(r["field"]), schemas[obj][r["field"]])
            if r["record_id"] not in current:
                p.counts["not_found"] += 1
            elif now_value != r["after"]:
                p.counts["never_landed" if r["status"] == "sending" and now_value == r["before"]
                         else "changed_since"] += 1  # fmt: skip
            else:
                p.rows.append({"object": obj, "record_id": r["record_id"], "field": r["field"],
                               "before": r["after"], "after": r["before"]})  # fmt: skip
    p.counts["planned"] = len(p.rows)
    _store(conn, tenant, c, p, account, now, of)
    return p


# --- apply ---------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Applied:
    run_id: str
    status: str  # applied | stopped
    counts: Mapping[str, int]
    reason: str = ""


def batches(adapter: Adapter, planned: Sequence[Mapping[str, Any]]) -> list[tuple[str, list[str]]]:
    """(object, record ids) per batch call: each record once, at most `adapter.batch` records a call."""
    out = []
    for obj in OBJECTS:
        rids = sorted({r["record_id"] for r in planned if r["object"] == obj})
        out += [(obj, rids[i:i + adapter.batch]) for i in range(0, len(rids), adapter.batch)]
    return out


def check_apply(conn: sqlite3.Connection, tenant: str, adapter: Adapter, run_id: str, *, now: datetime | None = None,
                cleanup: bool = False, load: bool = False,
                hours: int = PREVIEW_HOURS) -> tuple[dict[str, Any], list[dict[str, Any]]]:  # fmt: skip
    """The run and its planned rows, if it may be applied now (before anyone is asked); else WritebackError. `hours` is
    how old it may be."""
    now = now or datetime.now(UTC)
    r = run(conn, tenant, run_id)
    c = connection(conn, tenant, adapter.crm, undo=r["kind"] == "undo")
    if r["crm"] != adapter.crm:
        raise WritebackError(f"run {run_id} is a {r['crm']} preview, not {adapter.crm}")
    held = conn.execute("SELECT 1 FROM crm_cleanups WHERE tenant = ? AND run_id = ?", (tenant, run_id)).fetchone()
    if held is not None and not cleanup:  # its saved files and last question would be passed by
        raise WritebackError(f"run {run_id} is a cleanup: apply it with make crm-cleanup")
    held = conn.execute("SELECT 1 FROM crm_loads WHERE tenant = ? AND run_id = ?", (tenant, run_id)).fetchone()
    if held is not None and not load:
        raise WritebackError(f"run {run_id} loads a file: apply it with make crm-load")
    if r["status"] != "previewed":
        raise WritebackError(f"run {run_id} is {r['status']}: a preview is applied once; make a new one")
    if datetime.fromisoformat(r["made_at"].replace("Z", "+00:00")) < now - timedelta(hours=hours):
        said = f"{hours} hours" if hours <= PREVIEW_HOURS else f"{hours // 24} days"
        raise WritebackError(f"run {run_id} is older than {said}: make a new preview")
    if r["dropped"]:
        raise WritebackError(f"run {run_id} left out {r['dropped']} change(s) it could not write: fix the input "
                             "and make a new preview")  # fmt: skip
    if r["settings_sha256"] != digest(c):
        raise WritebackError(f"the write-back settings changed after run {run_id}: make a new preview")
    return r, rows(conn, tenant, run_id, "planned")


def apply(conn: sqlite3.Connection, tenant: str, adapter: Adapter, run_id: str, *, client: Client,
          who: str, now: Callable[[], datetime] = lambda: datetime.now(UTC),
          cleanup: bool = False, load: bool = False, hours: int = PREVIEW_HOURS) -> Applied:  # fmt: skip
    """Send a stored preview's planned rows. `client` carries the person's yes (`approver`)."""
    r, planned = check_apply(conn, tenant, adapter, run_id, now=now(), cleanup=cleanup, load=load, hours=hours)
    c = connection(conn, tenant, adapter.crm, undo=r["kind"] == "undo")
    if adapter.account(client, c.settings) != r["account"]:
        raise WritebackError(f"run {run_id} was previewed on another {adapter.crm} account than this connection "
                             "reaches")  # fmt: skip
    schemas = _schemas(adapter, client, {o: [x["field"] for x in planned if x["object"] == o]
                                         for o in {x["object"] for x in planned}},
                       contact=load or r["kind"] == "undo",
                       numbers=phones(c.settings, adapter.crm) if cleanup else {})  # fmt: skip
    with conn:
        conn.execute("UPDATE crm_write_runs SET status = 'applying', approved_by = ?, approved_at = ? WHERE "
                     "tenant = ? AND run_id = ?", (who, stamp(now()), tenant, run_id))  # fmt: skip
    counts: Counter[str] = Counter()
    status, reason = "applied", ""
    by_record: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for x in planned:
        by_record[x["object"], x["record_id"]].append(x)
    for obj, rids in batches(adapter, planned):
        if r["kind"] == "write" and not ig.get(conn, tenant, c.provider.name).enabled:  # the kill switch
            status, reason = "stopped", "write-back was turned off during the run"
            break
        mine = [x for rid in rids for x in by_record[obj, rid]]
        names = sorted({x["field"] for x in mine})
        try:
            current = adapter.read(client, obj, rids, names)
        except (CallFailed, WritebackError) as err:  # nothing of this batch was sent; earlier ones stay undoable
            why = error_code(err) if isinstance(err, CallFailed) else str(err)
            status, reason = "stopped", f"the CRM could not be read ({why})"
            break
        send: list[dict[str, Any]] = []
        with conn:
            for x in mine:
                now_value = canonical(current.get(x["record_id"], {}).get(x["field"]), schemas[obj][x["field"]])
                if x["record_id"] not in current or now_value != x["before"]:
                    _mark(conn, tenant, run_id, obj, x["record_id"], x["field"], "skipped_changed", None, now())
                    counts["skipped_changed"] += 1
                else:
                    _mark(conn, tenant, run_id, obj, x["record_id"], x["field"], "sending", None, now())
                    send.append(x)
        if not send:
            continue
        body: dict[str, dict[str, str | None]] = {}
        for x in send:
            body.setdefault(x["record_id"], {})[x["field"]] = x["after"]
        try:
            answer = adapter.update(client, obj, body, schemas[obj])
        except guard.GuardRefused as err:
            _finish_batch(conn, tenant, run_id, send, {x["record_id"]: err.result.rule_id for x in send}, now(),
                          counts)  # fmt: skip
            status, reason = "stopped", "not approved by a person"
            break
        except CallFailed as err:
            code = error_code(err)
            if err.status in (0, 408) or err.status >= 429 or err.tries > 1:
                counts["sending"] += len(send)
                status, reason = "stopped", f"the CRM did not answer ({code}): whether the batch landed is unknown"
                break
            _finish_batch(conn, tenant, run_id, send, {x["record_id"]: code for x in send}, now(), counts)
            status, reason = "stopped", f"the CRM refused a whole batch ({code})"
            break
        except Unknown:
            counts["sending"] += len(send)
            status, reason = "stopped", "the CRM's answer was unreadable: whether the batch landed is unknown"
            break
        _finish_batch(conn, tenant, run_id, send, answer, now(), counts)
    with conn:
        conn.execute("UPDATE crm_write_runs SET status = ? WHERE tenant = ? AND run_id = ?", (status, tenant, run_id))
        if r["kind"] == "undo":
            for x in rows(conn, tenant, run_id, "written"):
                conn.execute("UPDATE crm_writes SET status = 'undone', at = ? WHERE tenant = ? AND run_id = ? AND "
                             "object = ? AND record_id = ? AND field = ? AND status IN ('written', 'sending')",
                             (stamp(now()), tenant, r["undo_of"], x["object"], x["record_id"], x["field"]))  # fmt: skip
        ig.log_event(conn, tenant, c.provider.name, f"write-back {status}",
                     f"{r['kind']} {run_id}: {counts['written']} written, {counts['failed']} failed")  # fmt: skip
    return Applied(run_id, status, dict(counts), reason)


def settled(at: str, now: datetime) -> bool:
    """Whether a call sent at `at` with its answer lost is old enough to say it never landed."""
    return datetime.fromisoformat(at.replace("Z", "+00:00")) <= now - timedelta(minutes=SETTLE_MINUTES)


def settle(conn: sqlite3.Connection, tenant: str, adapter: Adapter, run_id: str, *, client: Client,
           now: datetime) -> None:  # fmt: skip
    """Read the fields a run left `sending` and record which of them landed. One someone has changed since stays
    unknown. Sends nothing."""
    mine = rows(conn, tenant, run_id, "sending")
    schemas = _schemas(adapter, client, {o: [r["field"] for r in mine if r["object"] == o]
                                         for o in {r["object"] for r in mine}}, contact=True)  # fmt: skip
    for obj, fields in schemas.items():
        rids = sorted({r["record_id"] for r in mine if r["object"] == obj})
        current = _current(adapter, client, obj, rids, sorted(fields))
        with conn:
            for r in (r for r in mine if r["object"] == obj and r["record_id"] in current):
                value = canonical(current[r["record_id"]].get(r["field"]), fields[r["field"]])
                if value == r["after"]:
                    _mark(conn, tenant, run_id, obj, r["record_id"], r["field"], "written", None, now)
                elif value == r["before"] and settled(r["at"], now):
                    _mark(conn, tenant, run_id, obj, r["record_id"], r["field"], "failed", "never landed", now)


def error_code(err: CallFailed) -> str:
    """The CRM's error code (HubSpot's category, Salesforce's errorCode) if it is a plain code, else the status."""
    code = crm.error_code(err.body)
    return code if code and CODE.fullmatch(code) else f"HTTP {err.status}" if err.status else "no answer"


def _finish_batch(conn: sqlite3.Connection, tenant: str, run_id: str, send: Sequence[Mapping[str, Any]],
                  answer: Mapping[str, str | None], at: datetime, counts: Counter[str]) -> None:  # fmt: skip
    with conn:
        for x in send:
            if x["record_id"] not in answer:
                counts["sending"] += 1  # the CRM didn't say: left `sending`, settled by undo
                continue
            code = answer[x["record_id"]]
            status = "written" if code is None else "failed"
            _mark(conn, tenant, run_id, x["object"], x["record_id"], x["field"], status, code, at)
            counts[status] += 1
