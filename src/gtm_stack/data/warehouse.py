"""The warehouse: ordered SQL migrations, a loader and the read-only engine link.

SQLite (standard library) for the demo; the SQL itself stays Postgres-compatible.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

MIGRATIONS = Path(__file__).with_name("migrations")


class MigrationError(RuntimeError):
    pass


# How long a write waits for another job's write to finish before failing with "database is locked".
BUSY_TIMEOUT_S = 30.0


def connect(path: str | Path) -> sqlite3.Connection:
    """A connection that waits up to BUSY_TIMEOUT_S for another process's write, in WAL mode for a file, so jobs
    that share a database (a sync and an inbound run, enrichment from several runs) queue instead of failing and
    readers never wait on a writer."""
    conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def remove(path: str | Path) -> None:
    """Delete a database file with its WAL and lock files, so a new database at that path starts empty (a WAL file
    left behind could be replayed into it)."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def migrate(conn: sqlite3.Connection, folder: Path = MIGRATIONS) -> list[str]:
    """Apply new `NNN_*.sql` files in order, each in one transaction. Refuses to run if an applied file was edited
    afterwards. A migration file must not hold its own BEGIN or COMMIT, VACUUM or `PRAGMA foreign_keys`: those
    can't run inside the transaction this wraps it in."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, sha256 TEXT NOT NULL)")
    applied = {r["name"]: r["sha256"] for r in conn.execute("SELECT name, sha256 FROM schema_migrations")}
    done = []
    for path in sorted(folder.glob("[0-9][0-9][0-9]_*.sql")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if path.name in applied:
            if applied[path.name] != digest:
                raise MigrationError(f"{path.name} changed after it was applied; add a new migration instead")
            continue
        # executescript commits on its own, so the BEGIN is part of the script: one migration is all or nothing, and
        # a re-run after a fix starts clean instead of failing on the tables a half-run left behind.
        try:
            conn.executescript("BEGIN;\n" + path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (name, sha256) VALUES (?, ?)", (path.name, digest))
            conn.commit()
        except sqlite3.Error as err:
            conn.rollback()
            raise MigrationError(f"{path.name} failed and was rolled back: {err}") from err
        done.append(path.name)
    return done


def load(
    conn: sqlite3.Connection, table: str, rows: Iterable[Mapping[str, Any]], *, skip_existing: bool = False
) -> int:
    """Insert rows into one table, all or nothing. With `skip_existing`, rows whose key is already there are left
    alone (`ON CONFLICT DO NOTHING`, on SQLite and Postgres), and the count is of rows actually inserted."""
    rows = list(rows)
    if not rows:
        return 0
    cols = list(rows[0])
    if not table.isidentifier() or not all(c.isidentifier() for c in cols):
        raise ValueError(f"bad table or column name in {table}")
    # Names are checked as identifiers just above; values are bound with ?.
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"  # nosec B608
    if skip_existing:
        sql += " ON CONFLICT DO NOTHING"
    before = conn.total_changes
    with conn:
        conn.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
    return conn.total_changes - before if skip_existing else len(rows)


def upsert(conn: sqlite3.Connection, table: str, rows: Iterable[Mapping[str, Any]], *, key: str,
           keep: Iterable[str] = ()) -> int:  # fmt: skip
    """Insert rows, or update the row with the same `key`, all or nothing (`ON CONFLICT (key) DO UPDATE`, on SQLite
    and Postgres). Columns in `keep` are written on insert but never overwritten, such as a merge set by a person."""
    rows = list(rows)
    if not rows:
        return 0
    cols, keep = list(rows[0]), set(keep)
    if not table.isidentifier() or not all(c.isidentifier() for c in [*cols, key, *keep]) or key not in cols:
        raise ValueError(f"bad table, column or key name in {table}")
    sets = ", ".join(f"{c} = excluded.{c}" for c in cols if c != key and c not in keep)
    # Names are checked as identifiers just above; values are bound with ?.
    sql = (f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "  # nosec B608
           f"ON CONFLICT ({key}) DO " + (f"UPDATE SET {sets}" if sets else "NOTHING"))  # nosec B608
    with conn:
        conn.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
    return len(rows)


def rows(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    if not table.isidentifier():
        raise ValueError(f"bad table name {table}")
    # The table name is checked as an identifier just above.
    return [dict(r) for r in conn.execute(f"SELECT * FROM {table}")]  # nosec B608
