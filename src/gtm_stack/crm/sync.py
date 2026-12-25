"""Scheduled CRM sync: keep a warehouse current with one company's CRM, read-only.

A run is `full` (every record, then records the CRM no longer has are removed) or `incremental` (records modified
since the last successful run, re-reading a 10-minute overlap because the CRM's search index can lag). `auto`
runs full when there is no earlier run, the field mapping changed, or the last full one is older than
`full_every`, else incremental. A failed or interrupted pull blocks both planners until a complete full run.
This also applies when the next scheduler call explicitly requests an incremental run.

Rows are written as they arrive (upserts, so a re-read record is updated, never doubled). A record the CRM no
longer has is marked `deleted_in_crm_at`, never destroyed: a record that comes back is unmarked, and the merges,
attribution and enrichment on it survive. Before each full run the warehouse is copied to `warehouse.db.bak`.
The high-water mark
moves only when the whole run succeeds, and never past the run's start, so anything changed while a run reads is
read again by the next one. Every run is recorded in `crm_sync_runs` with counts and a fixed failure message,
never a record's values or a token.
"""

from __future__ import annotations

import fcntl
import os
import sqlite3
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gtm_stack import crm
from gtm_stack.data import warehouse

OVERLAP = timedelta(minutes=10)
# Marks come from this computer's clock and are compared with the CRM's times; past this drift the overlap no
# longer covers it, so the run stops before moving a mark.
MAX_SKEW = timedelta(minutes=5)
KEYS = {"segments": "segment_id", "accounts": "account_id", "contacts": "contact_id", "opportunities": "opp_id",
        "signals": "signal_id", "leads": "lead_id"}  # fmt: skip
# Columns other parts of GTM Stack fill (a merge a person approved, attribution, enrichment): written when a row is
# new, never overwritten by a re-read.
KEEP = {"accounts": ("merged_into",), "contacts": ("seniority",), "opportunities": ("first_touch_id",)}
# Leads the token may not read keep a mark too: a daily full run reads them once it may.
OBJECTS = ("accounts", "contacts", "opportunities", "leads")
# A full run that would mark more than a tenth of what a table held before the run, or more than 500 rows,
# stops: a token that suddenly sees less (a permission change, another portal) must not hide the warehouse.
# Marking a handful of rows is ordinary churn and never stops a run. `allow_large_delete` is the reviewed override.
MAX_DELETE_SHARE = 0.1
MAX_DELETE_ROWS = 500
SMALL_DELETE = 5

# (kind of record, id) -> the record it is now, since our own cleanups merged it into another (`cleanup.now_ids`)
NowId = Callable[[str, str], str]
# (since per table, or None for a full pull; the sink that writes rows as they arrive) -> the finished import
Puller = Callable[[Mapping[str, str] | None, Callable[[crm.Import], None]], crm.Import]


class SyncRefused(RuntimeError):
    """The run stopped before changing the warehouse in a way a person should look at first."""

    kind = "sync_refused"  # for run health: a code, never the message


class Busy(SyncRefused):
    """Another run holds the lock."""

    kind = "busy"


@dataclass(frozen=True)
class Result:
    run_id: str
    mode: str
    imp: crm.Import
    deleted: dict[str, int]


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def when(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def needs_recovery(conn: sqlite3.Connection, name: str) -> bool:
    """Run history is the durable marker. An incremental cannot clear a partial or interrupted pull."""
    row = conn.execute(
        "SELECT status FROM crm_sync_runs WHERE crm = ? AND (mode = 'full' OR status != 'ok') "
        "ORDER BY rowid DESC LIMIT 1", (name,)
    ).fetchone()
    return row is None or row[0] != "ok"


def choose_mode(conn: sqlite3.Connection, name: str, mode: str, *, now: datetime, full_every: timedelta,
                mapping_id: str = "") -> str:  # fmt: skip
    """`full` or `incremental`. Incremental needs a mark for every object, so without one any run is full."""
    state = conn.execute("SELECT count(*) FROM crm_sync_state WHERE crm = ?", (name,)).fetchone()[0]
    if state < len(OBJECTS) or mode == "full" or needs_recovery(conn, name):
        return "full"
    if mode == "incremental":
        return mode
    last_ok = conn.execute("SELECT max(finished_at) FROM crm_sync_runs WHERE crm = ? AND mode = 'full' "
                           "AND status = 'ok'", (name,)).fetchone()[0]  # fmt: skip
    mapped = conn.execute("SELECT mapping FROM crm_sync_runs WHERE crm = ? AND status = 'ok' "
                          "ORDER BY finished_at DESC LIMIT 1", (name,)).fetchone()  # fmt: skip
    if mapped is not None and mapped[0] != mapping_id:
        return "full"  # rows read under the old mapping must not sit beside rows read under the new one
    due = last_ok is None or now - when(last_ok) >= full_every
    return "full" if due else "incremental"


def writer(conn: sqlite3.Connection, excluded: frozenset[str] = frozenset()) -> Callable[[crm.Import], None]:
    """Write the import's waiting rows: segments first (accounts point at them), each table's batch all or
    nothing. A re-read account's signals are replaced by what it holds now, so a date cleared in the CRM drops
    its signal."""

    def sink(imp: crm.Import) -> None:
        imp.exclude_contacts(excluded)
        batch = imp.take()
        for table, rows in batch.items():
            if table == "signals":  # no commit here: the upsert below commits both, or rolls both back
                conn.executemany("DELETE FROM signals WHERE account_id = ?",
                                 [(a["account_id"],) for a in batch["accounts"]])  # fmt: skip
            warehouse.upsert(conn, table, rows, key=KEYS[table], keep=KEEP.get(table, ()))

    return sink


def _mine(conn: sqlite3.Connection, table: str, prefix: str) -> list[str]:
    """This CRM's rows in a table that are not marked deleted."""
    key = KEYS[table]
    # Table and key names come from KEYS, a constant; the prefix is bound with ?.
    return [r[0] for r in conn.execute(f"SELECT {key} FROM {table} WHERE substr({key}, 1, ?) = ? "  # nosec B608
                                       "AND deleted_in_crm_at IS NULL", (len(prefix), prefix))]  # fmt: skip


def counts(conn: sqlite3.Connection, name: str) -> dict[str, int]:
    """This CRM's rows per table, taken before a run so the delete guard compares with what was there."""
    return {t: len(_mine(conn, t, f"{name}:")) for t in OBJECTS}


def sweep(conn: sqlite3.Connection, imp: crm.Import, before: Mapping[str, int], at: datetime, *,
          allow_large_delete: bool = False, now_id: NowId = lambda kind, i: i) -> dict[str, int]:  # fmt: skip
    """After a complete full pull: mark this CRM's rows the pull did not return (deleted or merged in the CRM, or
    now skipped) with `deleted_in_crm_at`. Nothing is removed, so nothing is lost if the CRM shows a record again.
    Returns the rows marked per table. A record our own cleanup merged into one that this pull returned is marked too,
    but doesn't count against the limit: a person approved that merge."""
    prefix = f"{imp.crm}:"
    gone: dict[str, list[str]] = {}
    for table in reversed(OBJECTS):
        seen = {prefix + k for t, k in imp.ids if t == table}
        gone[table] = [i for i in _mine(conn, table, prefix) if i not in seen]
        kind = "contacts" if table == "leads" else table  # leads hold the contacts too, under the same id
        into = {i: prefix + now_id(kind, i.removeprefix(prefix)) for i in gone[table]}
        n = sum(into[i] not in seen for i in gone[table])
        big = n > MAX_DELETE_SHARE * before.get(table, 0) or n > MAX_DELETE_ROWS
        # Leads the token may no longer read are all marked, so nobody works from an old copy of them.
        if n > SMALL_DELETE and big and not allow_large_delete and table not in imp.unread:
            raise SyncRefused(f"{imp.crm} {table}: the full pull would mark {n} of the {before.get(table, 0)} rows "
                              "held before this run as deleted; check the token's access, then run again with "
                              "--allow-large-delete")  # fmt: skip
    with conn:
        for table, ids in gone.items():
            conn.executemany(f"UPDATE {table} SET deleted_in_crm_at = ? WHERE {KEYS[table]} = ?",  # nosec B608
                             [(iso(at), i) for i in ids])  # fmt: skip
    return {t: len(ids) for t, ids in gone.items()}


def backup(conn: sqlite3.Connection, path: Path) -> None:
    """A consistent copy of the warehouse (SQLite's online backup), kept until the next full run."""
    target = sqlite3.connect(path)
    try:
        conn.backup(target)
    finally:
        target.close()


def run(conn: sqlite3.Connection, name: str, pull: Puller, *, mode: str = "auto",
        full_every: timedelta = timedelta(hours=24), allow_large_delete: bool = False, mapping_id: str = "",
        excluded: frozenset[str] = frozenset(), now_id: NowId = lambda kind, i: i,
        backup_to: Path | None = None, server_time: Callable[[], datetime | None] = lambda: None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Result:  # fmt: skip
    """One sync run. Raises `crm.ImportFailed`, `SyncRefused` or anything else after recording the run as failed.
    Call it holding `lock`."""
    started = clock()
    with conn:  # a run that was killed left its row 'running'; only one run holds the lock, so it is over
        conn.execute("UPDATE crm_sync_runs SET status = 'failed', detail = 'interrupted' "
                     "WHERE crm = ? AND status = 'running'", (name,))  # fmt: skip
    mode = choose_mode(conn, name, mode, now=started, full_every=full_every, mapping_id=mapping_id)
    if mode == "full" and backup_to is not None:
        backup(conn, backup_to)
    run_id = str(uuid.uuid4())
    with conn:
        conn.execute("INSERT INTO crm_sync_runs (run_id, crm, mode, started_at, status, mapping) "
                     "VALUES (?, ?, ?, ?, 'running', ?)", (run_id, name, mode, iso(started), mapping_id))  # fmt: skip
    state = dict(conn.execute("SELECT object, since FROM crm_sync_state WHERE crm = ?", (name,)).fetchall())
    since = None if mode == "full" else {o: iso(when(s) - OVERLAP) for o, s in state.items()}
    try:
        before = counts(conn, name)
        sink = writer(conn, excluded)
        imp = pull(since, sink)
        sink(imp)
        crm_now = server_time()  # the CRM's clock when the run began (its first reply's Date header)
        if crm_now is not None and abs(crm_now - started) > MAX_SKEW:
            off = int(abs(crm_now - started).total_seconds() // 60)
            raise SyncRefused(f"this computer's clock is {off} minutes off the CRM's; set it to update "
                              "automatically, then run again")  # fmt: skip
        deleted = sweep(conn, imp, before, started, allow_large_delete=allow_large_delete,
                        now_id=now_id) if mode == "full" else {}  # fmt: skip
    except (crm.ImportFailed, SyncRefused) as err:
        _finish(conn, run_id, "failed", clock(), detail=str(err))
        raise
    except BaseException as err:  # also an interrupt: the row must not stay 'running'
        _finish(conn, run_id, "failed", clock(), detail=f"unexpected {type(err).__name__}")
        raise
    loaded = sum(n for k, n in imp.counts.items() if k.endswith(":loaded"))
    skipped = sum(imp.counts.values()) - loaded
    with conn:
        for obj in OBJECTS:
            # Never past this run's start: a change made while this run read is read again by the next one. Never
            # behind the start minus the overlap either, so a quiet run moves the mark on and the next one reads 0.
            floor = iso(started - OVERLAP)
            newest = iso(started) if mode == "full" else min(max(imp.newest.get(obj, floor), floor), iso(started))
            conn.execute("INSERT INTO crm_sync_state (crm, object, since) VALUES (?, ?, ?) "
                         "ON CONFLICT (crm, object) DO UPDATE SET since = excluded.since "
                         "WHERE excluded.since > crm_sync_state.since", (name, obj, newest))  # fmt: skip
        crm.mark_read(conn, imp, started, whole=mode == "full")
        _finish(conn, run_id, "ok", clock(), loaded=loaded, skipped=skipped, deleted=sum(deleted.values()))
    return Result(run_id, mode, imp, deleted)


def _finish(conn: sqlite3.Connection, run_id: str, status: str, at: datetime, *, detail: str | None = None,
            loaded: int = 0, skipped: int = 0, deleted: int = 0) -> None:  # fmt: skip
    with conn:
        conn.execute("UPDATE crm_sync_runs SET status = ?, finished_at = ?, detail = ?, loaded = ?, skipped = ?, "
                     "deleted = ? WHERE run_id = ?",
                     (status, iso(at), detail, loaded, skipped, deleted, run_id))  # fmt: skip


def runs(conn: sqlite3.Connection, name: str) -> list[dict[str, object]]:
    return [dict(r) for r in conn.execute("SELECT * FROM crm_sync_runs WHERE crm = ? ORDER BY started_at", (name,))]


def last_full(conn: sqlite3.Connection, name: str) -> str | None:
    """When the last good full run (the one that removes deleted records) finished."""
    found = conn.execute("SELECT max(finished_at) FROM crm_sync_runs WHERE crm = ? AND mode = 'full' "
                         "AND status = 'ok'", (name,)).fetchone()[0]  # fmt: skip
    return str(found) if found else None


def has_history(path: Path, name: str) -> bool:
    """True when a warehouse at `path` is kept by `crm-sync` for this CRM (so a fresh import must not replace it)."""
    if not path.exists():
        return False
    conn = sqlite3.connect(path)
    try:
        found = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'crm_sync_runs'").fetchone()
        return found is not None and conn.execute("SELECT 1 FROM crm_sync_runs WHERE crm = ? LIMIT 1",
                                                  (name,)).fetchone() is not None  # fmt: skip
    finally:
        conn.close()


@contextmanager
def lock(path: Path) -> Iterator[None]:
    """One run per CRM at a time: `crm-sync` and `crm-import` both take it, and a run started while another holds
    it is refused. The kernel releases it when the holder exits or dies, so a crash never leaves it stuck."""
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(f"another run is using this warehouse (lock {path.name})") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        yield
    finally:
        os.close(fd)  # closing releases the lock; the file stays, which is harmless
