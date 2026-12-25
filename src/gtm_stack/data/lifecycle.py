"""A business's data over its life: back it up, restore it, erase one person, and delete everything at offboarding.

Every step returns a receipt: what was done, row counts per table, and a check run afterwards that proves nothing
is left. Receipts name tables and counts only, never an address or a record's contents (a person appears only as
the SHA-256 of their address, as the warehouse already stores it).
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Where a person's address hash lives, table by table. Touches go with the erased contacts' ids.
PERSON_COLUMNS = {
    "contacts": "email_hash",
    "inbound_leads": "email_hash",
    "email_sends": "to_sha256",
    "email_events": "to_sha256",
    "email_sequences": "to_sha256",
    "email_test_versions": "to_sha256",
    "outreach_log": "to_sha256",
    "outreach_answers": "to_sha256",
    "person_ids": "to_sha256",
    "leads": "email_hash",
    "revenue_listed": "person_sha256",
}
HASH_LEN = 64
LOCK_WAIT = 5.0  # seconds a restore waits for another run to let go of the database


class LifecycleError(RuntimeError):
    """A backup, restore, erasure or purge was refused or could not be proven."""


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")
    return sorted(r[0] for r in rows)


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    # Table names come from sqlite_master, never from input.
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}  # nosec B608


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def seal(receipt: dict[str, Any]) -> dict[str, Any]:
    """Add the receipt's own SHA-256 (over its sorted JSON), so a stored copy can be checked for edits."""
    body = {k: v for k, v in receipt.items() if k != "receipt_sha256"}
    body["receipt_sha256"] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return body


def _check_hash(value: str) -> str:
    v = value.strip().lower()
    if len(v) != HASH_LEN or any(c not in "0123456789abcdef" for c in v):
        raise LifecycleError("a person is named by the SHA-256 of their address (64 hex characters)")
    return v


def person_ids(conn: sqlite3.Connection, email_sha256: str) -> set[tuple[str, str]]:
    """The (kind, hash) of each phone number and LinkedIn page one person has in a CRM's copy, read before they are
    erased: another record of theirs may hold only the number."""
    if "leads" not in _tables(conn):
        return set()
    rows = conn.execute("SELECT phone_ids, page_ids FROM leads WHERE email_hash = ?", (_check_hash(email_sha256),))
    return {(kind, i) for r in rows for kind, ids in zip(("phone", "linkedin"), r, strict=True) for i in ids.split(",")
            if i}  # fmt: skip


def stop_ids(conn: sqlite3.Connection, tenant: str, ids: Iterable[tuple[str, str]]) -> None:
    """Keep these numbers and pages as asked not to be contacted (`stopped_ids`)."""
    with conn:
        conn.executemany("INSERT INTO stopped_ids (tenant, kind, id_sha256, at) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT DO NOTHING", [(tenant, kind, i, _now()) for kind, i in sorted(ids)])  # fmt: skip


def asked_to_stop(conn: sqlite3.Connection, tenant: str) -> tuple[set[str], set[str]]:
    """The address hashes of everyone who asked us for no more email, and of those who asked to be erased. A bounce is
    not a request, and neither is a stop for one campaign or list."""
    rows = conn.execute("SELECT email_sha256, source FROM email_suppressions WHERE tenant = ? AND scope = 'global' AND "
                        "reason NOT IN ('hard_bounce', 'soft_bounce') AND (expires_at IS NULL OR expires_at > ?)",
                        (tenant, _now())).fetchall()  # fmt: skip
    return {r["email_sha256"] for r in rows}, {r["email_sha256"] for r in rows if r["source"] == "erasure"}


def erase_person(conn: sqlite3.Connection, tenant: str, email_sha256: str) -> dict[str, Any]:
    """Remove one person from every table, then keep their hash on the do-not-email list so the opt-out still holds.

    That row and the hashes of their phone numbers and LinkedIn pages (`stopped_ids`) are all that is kept, on purpose:
    without them a later import could contact them again."""
    h = _check_hash(email_sha256)
    tables = set(_tables(conn))
    deleted: dict[str, int] = {}
    conn.execute("PRAGMA secure_delete = ON")  # deleted rows are overwritten, not left in free pages
    with conn:
        if "contacts" in tables and "touches" in tables:
            ids = [r[0] for r in conn.execute("SELECT contact_id FROM contacts WHERE email_hash = ?", (h,))]
            deleted["touches"] = sum(
                conn.execute("DELETE FROM touches WHERE contact_id = ?", (i,)).rowcount for i in ids
            )
        if "inbound_leads" in tables:  # unlink later submissions marked as duplicates of the erased ones
            conn.execute(
                "UPDATE inbound_leads SET duplicate_of = NULL WHERE duplicate_of IN "
                "(SELECT submission_id FROM inbound_leads WHERE email_hash = ?)", (h,)
            )
        if "person_ids" in tables:
            conn.execute("INSERT INTO stopped_ids (tenant, kind, id_sha256, at) SELECT tenant, kind, id_sha256, ? "
                         "FROM person_ids WHERE to_sha256 = ? ON CONFLICT DO NOTHING", (_now(), h))  # fmt: skip
        for table, col in PERSON_COLUMNS.items():
            if table in tables:
                # Table and column names are this module's constants.
                deleted[table] = conn.execute(f"DELETE FROM {table} WHERE {col} = ?", (h,)).rowcount  # nosec B608
        kept = 0
        if "email_suppressions" in tables:
            kept = conn.execute(
                "INSERT INTO email_suppressions (tenant, email_sha256, at, reason, source) VALUES (?, ?, ?, 'manual', "
                "'erasure') "
                "ON CONFLICT DO NOTHING", (tenant, h, _now())
            ).rowcount
    left = {
        t: conn.execute(f"SELECT COUNT(*) FROM {t} WHERE {c} = ?", (h,)).fetchone()[0]  # nosec B608
        for t, c in PERSON_COLUMNS.items() if t in tables
    }
    if any(left.values()):  # e.g. a trigger that silently skips deletes
        raise LifecycleError("erasure could not be proven: rows remain")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # and the old pages leave the WAL file
    return seal({"action": "erase_person", "at": _now(), "tenant": tenant, "person_sha256": h,
                 "deleted": deleted, "remaining": left, "suppression_kept": True,
                 "suppression_added": bool(kept)})  # fmt: skip


def erase_from_packets(folder: Path, email_sha256: str, email_hash: Callable[[str], str]) -> dict[str, int]:
    """Remove one person's entries from every rep packet file under `folder` (`packets.json` and the run folders'
    `packets.jsonl` and `held.jsonl`), the only files GTM Stack writes an address to (plans, audits and outbound files
    hold hashes and ids only). `email_hash` is the warehouse's own hashing. A file that can't be read
    is refused before any changes."""
    h = _check_hash(email_sha256)
    files = removed = 0
    for half in [*folder.rglob("packets.*"), *folder.rglob("held.*")] if folder.is_dir() else []:
        if half.suffix in (".partial", ".tmp"):  # a copy a crash cut short, addresses and all
            half.unlink()
    names = ("packets.json", "packets.jsonl", "held.jsonl")
    paths = [p for name in names for p in sorted(folder.rglob(name))] if folder.is_dir() else []
    for path in paths:
        lines = path.suffix == ".jsonl"
        try:
            text = path.read_text(encoding="utf-8")
            items = [json.loads(x) for x in text.splitlines() if x.strip()] if lines else json.loads(text)
            if not all(isinstance(i["email"], str) for i in items):
                raise TypeError("email is not text")
            keep = [i for i in items if email_hash(i["email"]) != h]
        except (OSError, ValueError, TypeError, KeyError):
            raise LifecycleError(f"{path} can't be read as rep packets; fix or remove it, then erase again") from None
        if len(keep) == len(items):
            continue
        body = "".join(json.dumps(i) + "\n" for i in keep) if lines else json.dumps(keep, indent=2) + "\n"
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        tmp.replace(path)
        files, removed = files + 1, removed + len(items) - len(keep)
    return {"files_changed": files, "entries_removed": removed}


def purge_tenant(conn: sqlite3.Connection, tenant: str) -> dict[str, Any]:
    """Delete every row that belongs to one business, in every table that has a `tenant` column, and prove it."""
    if not tenant.strip():
        raise LifecycleError("name the business (tenant) to purge")
    scoped = [t for t in _tables(conn) if "tenant" in _columns(conn, t)]
    deleted: dict[str, int] = {}
    with conn:
        # Tables go in name order, so a run can go before the rows that point at it: check the links at the end.
        conn.execute("BEGIN")
        conn.execute("PRAGMA defer_foreign_keys = ON")
        for t in scoped:
            deleted[t] = conn.execute(f"DELETE FROM {t} WHERE tenant = ?", (tenant,)).rowcount  # nosec B608
    left = {t: conn.execute(f"SELECT COUNT(*) FROM {t} WHERE tenant = ?", (tenant,)).fetchone()[0]  # nosec B608
            for t in scoped}  # fmt: skip
    if any(left.values()):  # e.g. a trigger that silently skips deletes
        raise LifecycleError("purge could not be proven: rows remain")
    return seal({"action": "purge_tenant", "at": _now(), "tenant": tenant, "deleted": deleted, "remaining": left})


def keys_to_revoke(conn: sqlite3.Connection, tenant: str) -> list[dict[str, str]]:
    """The keys a business should revoke at offboarding: provider, setting and where it is kept (an environment
    variable name), never a value."""
    if "integrations" not in _tables(conn):
        return []
    out = []
    for provider, refs in conn.execute(
        "SELECT provider, secret_refs FROM integrations WHERE tenant = ? ORDER BY provider", (tenant,)
    ):
        for setting, where in sorted(json.loads(refs).items()):
            out.append({"provider": provider, "setting": setting, "kept_in": where})
    return out


def delete_folder(path: Path) -> dict[str, Any]:
    """Delete a folder of a business's data (an imported CRM's warehouse and scorecard) and prove it is gone."""
    files = sum(1 for p in path.rglob("*") if p.is_file()) if path.exists() else 0
    shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        raise LifecycleError(f"could not delete {path}")
    return {"folder": str(path), "files_deleted": files, "exists_after": False}


def backup(db: Path, dest: Path, *, keep: int = 14) -> dict[str, Any]:
    """A consistent copy of the warehouse (SQLite's online backup, safe while it is in use), with its SHA-256 beside
    it. Keeps the newest `keep` backups of this database in `dest` and deletes older ones."""
    if not db.is_file():
        raise LifecycleError(f"no database at {db}")
    if keep < 1:
        raise LifecycleError("keep at least one backup")
    dest.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    target = dest / f"{db.stem}-{stamp}.db"
    _copy(db, target)
    digest = sha256_file(target)
    # The source goes in a comment, which `sha256sum -c` skips: every warehouse has the same name, so nothing else says
    # for sure which one this is.
    target.with_suffix(".db.sha256").write_text(f"# from {db.resolve()}\n{digest}  {target.name}\n", encoding="utf-8")
    # Only this database's own backups: "warehouse-*.db" would also match warehouse-eu's, and prune them.
    own = re.compile(re.escape(db.stem) + r"-\d{8}T\d{12}Z\.db")
    old = sorted(p for p in dest.glob(f"{db.stem}-*.db") if own.fullmatch(p.name))[:-keep]
    for p in old:
        p.unlink()
        p.with_suffix(".db.sha256").unlink(missing_ok=True)
    return seal({"action": "backup", "at": _now(), "backup": str(target), "sha256": digest,
                 "pruned": len(old)})  # fmt: skip


def backup_source(backup_file: Path) -> Path | None:
    """The database a backup was made from, or None for a backup older than that record."""
    first = _sidecar(backup_file).split("\n", 1)[0]
    return Path(first.removeprefix("# from ")) if first.startswith("# from ") else None


def _sidecar(backup_file: Path) -> str:
    sidecar = backup_file.with_suffix(".db.sha256")
    if not backup_file.is_file() or not sidecar.is_file():
        raise LifecycleError("the backup or its .sha256 file is missing")
    return sidecar.read_text(encoding="utf-8")


def _copy(src_path: Path, dst_path: Path) -> None:
    """Copy one SQLite database to another through SQLite, so writes still in a WAL file are copied too."""
    src, out = sqlite3.connect(str(src_path)), sqlite3.connect(str(dst_path))
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()


def _keep_aside(db: Path) -> Path:
    """Keep the current database as `<name>.before-restore`. One too damaged for SQLite to use is moved there as it
    is, so a restore works when it is needed most. One in use is refused: SQLite's backup would wait forever."""
    kept = db.with_name(db.name + ".before-restore")
    fresh = db.with_name(db.name + ".before-restore.tmp")  # never copy onto an earlier kept file: it may be damaged
    fresh.unlink(missing_ok=True)
    damaged = False
    try:
        probe = sqlite3.connect(str(db), timeout=LOCK_WAIT, isolation_level=None)
        try:
            probe.execute("BEGIN EXCLUSIVE")
            probe.execute("ROLLBACK")
        finally:
            probe.close()
        _copy(db, fresh)
    except sqlite3.DatabaseError as err:
        fresh.unlink(missing_ok=True)
        if err.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise LifecycleError(f"{db} is in use; stop any run that uses it, then restore again") from None
        damaged = True
    for side in ("-wal", "-shm"):  # an earlier kept file's own: they must not be replayed into this one
        kept.with_name(kept.name + side).unlink(missing_ok=True)
    if not damaged:
        fresh.replace(kept)
        return kept
    db.replace(kept)
    for side in ("-wal", "-shm"):  # nor the damaged file's into the restored one
        if (own := db.with_name(db.name + side)).exists():
            own.replace(kept.with_name(kept.name + side))
    return kept


def restore(backup_file: Path, db: Path) -> dict[str, Any]:
    """Put a backup back after checking its SHA-256 and SQLite's integrity check. The current database is kept
    beside it as `<name>.before-restore` until a person deletes it."""
    want = _sidecar(backup_file).splitlines()[-1].split()[0]
    if sha256_file(backup_file) != want:
        raise LifecycleError("the backup does not match its SHA-256: it changed after it was made")
    check = sqlite3.connect(str(backup_file))
    try:
        ok = check.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.DatabaseError:
        ok = "not a database"
    finally:
        check.close()
    if ok != "ok":
        raise LifecycleError("the backup fails SQLite's integrity check")
    kept = _keep_aside(db) if db.exists() else None
    db.parent.mkdir(parents=True, exist_ok=True)
    _copy(backup_file, db)
    return seal({"action": "restore", "at": _now(), "from": str(backup_file), "sha256": want,
                 "previous_kept_at": str(kept) if kept else None})  # fmt: skip
