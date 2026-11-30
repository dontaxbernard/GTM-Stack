"""Scheduled CRM sync: keep a warehouse current with one company's CRM, read-only.

A run is `full` (every record, then records the CRM no longer has are removed) or `incremental` (records modified
since the last successful run, re-reading a 10-minute overlap because the CRM's search index can lag). `auto`
runs full when there is no earlier run, the field mapping changed, or the last full one is older than
`full_every`, else incremental. After a failed full run, `auto` waits a quarter of `full_every` before trying full
again and runs incremental meanwhile, so one refused run doesn't turn every hour into a whole-CRM pull.

Rows are written as they arrive (upserts, so a re-read record is updated, never doubled). The high-water mark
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
KEYS = {"segments": "segment_id", "accounts": "account_id", "contacts": "contact_id", "opportunities": "opp_id"}
# Columns other parts of GTM Stack fill (a merge a person approved, attribution, enrichment): written when a row is
# new, never overwritten by a re-read.
KEEP = {"accounts": ("merged_into",), "contacts": ("seniority",), "opportunities": ("first_touch_id",)}
OBJECTS = ("accounts", "contacts", "opportunities")
# A full run that would remove more than this share of what a table held before the run stops: a token that
# suddenly sees less (a permission change, another portal) must not empty the warehouse. Removing a handful of
# rows is ordinary churn and never stops a run. `allow_large_delete` is the reviewed override.
MAX_DELETE_SHARE = 0.1
SMALL_DELETE = 5

# (since per table, or None for a full pull; the sink that writes rows as they arrive) -> the finished import
Puller = Callable[[Mapping[str, str] | None, Callable[[crm.Import], None]], crm.Import]


class SyncRefused(RuntimeError):
    """The run stopped before changing the warehouse in a way a person should look at first."""


class Busy(SyncRefused):
    """Another run holds the lock."""


@dataclass(frozen=True)
class Result:
    run_id: str
    mode: str
    imp: crm.Import
    deleted: dict[str, int]
    merges_cleared: int = 0


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def when(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def choose_mode(conn: sqlite3.Connection, name: str, mode: str, *, now: datetime, full_every: timedelta,
                mapping_id: str = "") -> str:  # fmt: skip
    """`full` or `incremental`. Incremental needs a mark for every object, so without one any run is full."""
    state = conn.execute("SELECT count(*) FROM crm_sync_state WHERE crm = ?", (name,)).fetchone()[0]
    if state < len(OBJECTS) or mode == "full":
        return "full"
    if mode == "incremental":
        return mode
    last_ok = conn.execute("SELECT max(finished_at) FROM crm_sync_runs WHERE crm = ? AND mode = 'full' "
                           "AND status = 'ok'", (name,)).fetchone()[0]  # fmt: skip
    last_try = conn.execute("SELECT started_at, status FROM crm_sync_runs WHERE crm = ? AND mode = 'full' "
                            "ORDER BY started_at DESC LIMIT 1", (name,)).fetchone()  # fmt: skip
    mapped = conn.execute("SELECT mapping FROM crm_sync_runs WHERE crm = ? AND status = 'ok' "
                          "ORDER BY finished_at DESC LIMIT 1", (name,)).fetchone()  # fmt: skip
    if mapped is not None and mapped[0] != mapping_id:
        return "full"  # rows read under the old mapping must not sit beside rows read under the new one
    due = last_ok is None or now - when(last_ok) >= full_every
    backing_off = last_try is not None and last_try[1] == "failed" and now - when(last_try[0]) < full_every / 4
    return "full" if due and not backing_off else "incremental"


def writer(conn: sqlite3.Connection) -> Callable[[crm.Import], None]:
    """Write the import's waiting rows: segments first (accounts point at them), each table's batch all or
    nothing."""

    def sink(imp: crm.Import) -> None:
        for table, rows in imp.take().items():
            warehouse.upsert(conn, table, rows, key=KEYS[table], keep=KEEP.get(table, ()))

    return sink


def _mine(conn: sqlite3.Connection, table: str, prefix: str) -> list[str]:
    key = KEYS[table]
    # Table and key names come from KEYS, a constant; the prefix is bound with ?.
    return [r[0] for r in conn.execute(f"SELECT {key} FROM {table} WHERE substr({key}, 1, ?) = ?",  # nosec B608
                                       (len(prefix), prefix))]  # fmt: skip


def counts(conn: sqlite3.Connection, name: str) -> dict[str, int]:
    """This CRM's rows per table, taken before a run so the delete guard compares with what was there."""
    return {t: len(_mine(conn, t, f"{name}:")) for t in OBJECTS}


def sweep(conn: sqlite3.Connection, imp: crm.Import, before: Mapping[str, int], *,
          allow_large_delete: bool = False) -> tuple[dict[str, int], int]:  # fmt: skip
    """After a complete full pull: remove this CRM's rows the pull did not return (deleted or merged in the CRM,
    or now skipped). Deals and contacts first, then accounts. A merge that pointed at a removed account has
    nothing left to point at, so it is cleared and counted. Returns (removed per table, merges cleared)."""
    prefix = f"{imp.crm}:"
    gone: dict[str, list[str]] = {}
    for table in ("opportunities", "contacts", "accounts"):
        seen = {prefix + k for t, k in imp.ids if t == table}
        gone[table] = [i for i in _mine(conn, table, prefix) if i not in seen]
        n = len(gone[table])
        if n > SMALL_DELETE and n > MAX_DELETE_SHARE * before.get(table, 0) and not allow_large_delete:
            raise SyncRefused(f"{imp.crm} {table}: the full pull would remove {n} of the "
                              f"{before.get(table, 0)} rows held before this run; check the token's access, "
                              "then run again with --allow-large-delete")  # fmt: skip
    with conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS crm_gone (id TEXT PRIMARY KEY)")
        cleared = 0
        for table, ids in gone.items():
            conn.execute("DELETE FROM crm_gone")
            conn.executemany("INSERT INTO crm_gone (id) VALUES (?)", [(i,) for i in ids])
            if table == "accounts":
                cleared = conn.execute("UPDATE accounts SET merged_into = NULL "
                                       "WHERE merged_into IN (SELECT id FROM crm_gone)").rowcount  # fmt: skip
            conn.execute(f"DELETE FROM {table} WHERE {KEYS[table]} IN (SELECT id FROM crm_gone)")  # nosec B608
    return {t: len(ids) for t, ids in gone.items()}, cleared


def run(conn: sqlite3.Connection, name: str, pull: Puller, *, mode: str = "auto",
        full_every: timedelta = timedelta(hours=24), allow_large_delete: bool = False, mapping_id: str = "",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Result:  # fmt: skip
    """One sync run. Raises `crm.ImportFailed`, `SyncRefused` or anything else after recording the run as failed.
    Call it holding `lock`."""
    started = clock()
    with conn:  # a run that was killed left its row 'running'; only one run holds the lock, so it is over
        conn.execute("UPDATE crm_sync_runs SET status = 'failed', detail = 'interrupted' "
                     "WHERE crm = ? AND status = 'running'", (name,))  # fmt: skip
    mode = choose_mode(conn, name, mode, now=started, full_every=full_every, mapping_id=mapping_id)
    run_id = str(uuid.uuid4())
    with conn:
        conn.execute("INSERT INTO crm_sync_runs (run_id, crm, mode, started_at, status, mapping) "
                     "VALUES (?, ?, ?, ?, 'running', ?)", (run_id, name, mode, iso(started), mapping_id))  # fmt: skip
    state = dict(conn.execute("SELECT object, since FROM crm_sync_state WHERE crm = ?", (name,)).fetchall())
    since = None if mode == "full" else {o: iso(when(s) - OVERLAP) for o, s in state.items()}
    try:
        before = counts(conn, name)
        sink = writer(conn)
        imp = pull(since, sink)
        sink(imp)
        deleted, cleared = sweep(conn, imp, before, allow_large_delete=allow_large_delete) if mode == "full" \
            else ({}, 0)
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
            # Never past this run's start: a change made while this run read is read again by the next one.
            newest = iso(started) if mode == "full" else min(imp.newest.get(obj, iso(started)), iso(started))
            conn.execute("INSERT INTO crm_sync_state (crm, object, since) VALUES (?, ?, ?) "
                         "ON CONFLICT (crm, object) DO UPDATE SET since = excluded.since "
                         "WHERE excluded.since > crm_sync_state.since", (name, obj, newest))  # fmt: skip
        _finish(conn, run_id, "ok", clock(), loaded=loaded, skipped=skipped, deleted=sum(deleted.values()),
                merges_cleared=cleared)  # fmt: skip
    return Result(run_id, mode, imp, deleted, cleared)


def _finish(conn: sqlite3.Connection, run_id: str, status: str, at: datetime, *, detail: str | None = None,
            loaded: int = 0, skipped: int = 0, deleted: int = 0, merges_cleared: int = 0) -> None:  # fmt: skip
    with conn:
        conn.execute("UPDATE crm_sync_runs SET status = ?, finished_at = ?, detail = ?, loaded = ?, skipped = ?, "
                     "deleted = ?, merges_cleared = ? WHERE run_id = ?",
                     (status, iso(at), detail, loaded, skipped, deleted, merges_cleared, run_id))  # fmt: skip


def runs(conn: sqlite3.Connection, name: str) -> list[dict[str, object]]:
    return [dict(r) for r in conn.execute("SELECT * FROM crm_sync_runs WHERE crm = ? ORDER BY started_at", (name,))]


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
