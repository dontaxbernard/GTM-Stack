"""Scheduled CRM sync: keep a warehouse current with one company's CRM, read-only.

A run is `full` (every record, then records the CRM no longer has are removed) or `incremental` (records modified
since the last successful run, re-reading a 10-minute overlap because the CRM's search index can lag). `auto`
runs full when there is no earlier run or the last full one is older than `full_every`, else incremental.

Rows are written as they arrive (upserts, so a re-read record is updated, never doubled), and the high-water mark
moves only when the whole run succeeds, so a failed run is simply repeated by the next one. Every run is recorded
in `crm_sync_runs` with counts and a fixed failure message, never a record's values or a token.
"""

from __future__ import annotations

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
OBJECTS = ("accounts", "contacts", "opportunities")
# A full run that would remove more than this share of a table's rows stops instead: a token that suddenly sees
# less (a permission change) must not empty the warehouse. `allow_large_delete` is the reviewed override. Removing
# a handful of rows is ordinary churn (a lost deal deleted in a small CRM) and never stops a run.
MAX_DELETE_SHARE = 0.5
SMALL_DELETE = 5
STALE_LOCK = timedelta(hours=6)

# (since per table, or None for a full pull; the sink that writes rows as they arrive) -> the finished import
Puller = Callable[[Mapping[str, str] | None, Callable[[crm.Import], None]], crm.Import]


class SyncRefused(RuntimeError):
    """The run stopped before changing the warehouse in a way a person should look at first."""


@dataclass(frozen=True)
class Result:
    run_id: str
    mode: str
    imp: crm.Import
    deleted: dict[str, int]


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def choose_mode(conn: sqlite3.Connection, name: str, mode: str, *, now: datetime, full_every: timedelta) -> str:
    if mode != "auto":
        return mode
    state = conn.execute("SELECT count(*) FROM crm_sync_state WHERE crm = ?", (name,)).fetchone()[0]
    last = conn.execute("SELECT max(finished_at) FROM crm_sync_runs WHERE crm = ? AND mode = 'full' AND status = 'ok'",
                        (name,)).fetchone()[0]  # fmt: skip
    return "full" if state < len(OBJECTS) or last is None or now - when(last) >= full_every else "incremental"


def when(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def writer(conn: sqlite3.Connection) -> Callable[[crm.Import], None]:
    """Write the import's waiting rows: segments first (accounts point at them), each table's batch all or nothing.
    A merge a person approved (`merged_into`) is never overwritten by a re-read."""

    def sink(imp: crm.Import) -> None:
        for table, rows in imp.take().items():
            warehouse.upsert(conn, table, rows, key=KEYS[table], keep=("merged_into",) if table == "accounts" else ())

    return sink


def sweep(conn: sqlite3.Connection, imp: crm.Import, *, allow_large_delete: bool = False) -> dict[str, int]:
    """After a complete full pull: remove this CRM's rows the pull did not return (deleted or merged in the CRM).
    Deals and contacts first, then accounts, after clearing merges that pointed at a removed account."""
    prefix = f"{imp.crm}:"
    gone: dict[str, list[str]] = {}
    for table in ("opportunities", "contacts", "accounts"):
        key = KEYS[table]
        seen = {prefix + k for t, k in imp.ids if t == table}
        # Table and key names come from KEYS, a constant; the prefix is bound with ?.
        have = [r[0] for r in conn.execute(f"SELECT {key} FROM {table} WHERE substr({key}, 1, ?) = ?",  # nosec B608
                                           (len(prefix), prefix))]  # fmt: skip
        gone[table] = [i for i in have if i not in seen]
        big = len(gone[table]) > SMALL_DELETE and len(gone[table]) > MAX_DELETE_SHARE * len(have)
        if big and not allow_large_delete:
            raise SyncRefused(f"{imp.crm} {table}: the full pull would remove {len(gone[table])} of {len(have)} "
                              "rows; check the token's access, then run again with --allow-large-delete")  # fmt: skip
    with conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS crm_gone (id TEXT PRIMARY KEY)")
        for table, ids in gone.items():
            conn.execute("DELETE FROM crm_gone")
            conn.executemany("INSERT INTO crm_gone (id) VALUES (?)", [(i,) for i in ids])
            if table == "accounts":
                conn.execute("UPDATE accounts SET merged_into = NULL WHERE merged_into IN (SELECT id FROM crm_gone)")
            conn.execute(f"DELETE FROM {table} WHERE {KEYS[table]} IN (SELECT id FROM crm_gone)")  # nosec B608
    return {t: len(ids) for t, ids in gone.items()}


def run(conn: sqlite3.Connection, name: str, pull: Puller, *, mode: str = "auto", now: datetime | None = None,
        full_every: timedelta = timedelta(hours=24), allow_large_delete: bool = False,
        clock: Callable[[], datetime] | None = None) -> Result:  # fmt: skip
    """One sync run. Raises `crm.ImportFailed` or `SyncRefused` after recording the run as failed."""
    clock = clock or (lambda: datetime.now(UTC))
    started = now or clock()
    mode = choose_mode(conn, name, mode, now=started, full_every=full_every)
    run_id = str(uuid.uuid4())
    with conn:
        conn.execute("INSERT INTO crm_sync_runs (run_id, crm, mode, started_at, status) VALUES (?, ?, ?, ?, 'running')",
                     (run_id, name, mode, iso(started)))  # fmt: skip
    state = dict(conn.execute("SELECT object, since FROM crm_sync_state WHERE crm = ?", (name,)).fetchall())
    since = None if mode == "full" else {o: iso(when(s) - OVERLAP) for o, s in state.items()}
    try:
        sink = writer(conn)
        imp = pull(since, sink)
        sink(imp)
        deleted = sweep(conn, imp, allow_large_delete=allow_large_delete) if mode == "full" else {}
    except (crm.ImportFailed, SyncRefused) as err:
        _finish(conn, run_id, "failed", clock(), detail=str(err))
        raise
    except Exception as err:
        _finish(conn, run_id, "failed", clock(), detail=f"unexpected {type(err).__name__}")
        raise
    loaded = sum(n for k, n in imp.counts.items() if k.endswith(":loaded"))
    skipped = sum(imp.counts.values()) - loaded
    with conn:
        for obj in OBJECTS:
            # A full run with no records of an object still starts the next incremental run at this run's start.
            newest = imp.newest.get(obj) or (iso(started) if mode == "full" else None)
            if newest is not None:
                conn.execute("INSERT INTO crm_sync_state (crm, object, since) VALUES (?, ?, ?) "
                             "ON CONFLICT (crm, object) DO UPDATE SET since = excluded.since "
                             "WHERE excluded.since > crm_sync_state.since", (name, obj, newest))  # fmt: skip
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


@contextmanager
def lock(path: Path, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Iterator[None]:
    """One sync per CRM at a time: a scheduler that starts a run while the last one is still going gets refused.
    A lock older than `STALE_LOCK` is from a run that died, and is taken over."""
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            break
        except FileExistsError:
            try:
                age = now() - datetime.fromtimestamp(path.stat().st_mtime, UTC)
            except FileNotFoundError:  # the holder finished between the two calls: try again
                continue
            if age < STALE_LOCK:
                held = int(age.total_seconds())
                raise SyncRefused(f"another sync is running (lock {path.name}, {held} s old)") from None
            path.unlink(missing_ok=True)
    else:
        raise SyncRefused(f"could not take the lock {path.name}")
    try:
        os.write(fd, f"{os.getpid()} {iso(now())}\n".encode())
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)
