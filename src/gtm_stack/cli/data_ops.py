"""`make data ARGS="..."`: back up, restore, erase one person, and offboard a business with a deletion receipt.

    bind --tenant T                               claim an existing single-business export root after verification
    backup [--db PATH] [--to DIR] [--keep N]      a consistent copy of each warehouse with its SHA-256
    restore BACKUP [--db PATH]                    check the backup's SHA-256 and integrity, then put it back
    erase --tenant T [--db PATH ...]              remove one person everywhere; their hash stays on do-not-email
    offboard --tenant T [--db PATH ...]           list keys to revoke, delete the business's rows and imported
                                                  CRM folders, and write a deletion receipt

Without `--db`, each command works on `out/warehouse.db` and every imported CRM warehouse (`out/crm/*/warehouse.db`).
The person to erase is typed at a prompt (or piped in), never on the command line, which would keep it in shell
history; it is hashed at once and never stored or printed. `restore` and `offboard` ask for a typed confirmation.
Receipts go to `out/receipts/` and hold table names, counts and hashes only. Exits 1 when a step is refused.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack.crm import sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.data.sample_data import email_hash

ROOT = Path(__file__).resolve().parents[3]


def _dbs(out: Path, given: Sequence[str]) -> list[Path]:
    if given:
        return [Path(d) for d in given]
    found = [out / "warehouse.db", *sorted((out / "crm").glob("*/warehouse.db"))]
    return [p for p in found if p.is_file()]


def _save(out: Path, receipt: dict[str, Any]) -> Path:
    folder = out / "receipts"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    path = folder / f"{receipt['action']}-{stamp}.json"
    path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def run(argv: Sequence[str], *, say: Callable[[str], None] = print, ask: Callable[[str], str] = input) -> int:
    ap = argparse.ArgumentParser(prog="data")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--db", action="append", default=[])
    b.add_argument("--to", type=Path)
    b.add_argument("--keep", type=int, default=14)
    r = sub.add_parser("restore")
    r.add_argument("backup", type=Path)
    r.add_argument("--db", type=Path)
    sub.add_parser("bind").add_argument("--tenant", required=True)
    for name in ("erase", "offboard"):
        p = sub.add_parser(name)
        p.add_argument("--tenant", required=True)
        p.add_argument("--db", action="append", default=[])
    args = ap.parse_args(argv)
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    try:
        with sync.lock(out / "exports.lock"):
            return _locked(args, out, ask, say)
    except (lifecycle.LifecycleError, sync.Busy) as err:
        say(f"data: REFUSED: {err}")
    except (OSError, ValueError, sqlite3.Error):
        say("data: incomplete, check warehouse and export files and retry")
    return 1


def _locked(args: argparse.Namespace, out: Path, ask: Callable[[str], str], say: Callable[[str], None]) -> int:
    if args.cmd == "bind":
        briefs.bind(out, args.tenant, adopt=True)
        return 0
    marker = out / "erasing.json"
    if args.cmd != "erase":
        briefs.ready(out)
    if args.cmd == "backup":
        dbs = _dbs(out, args.db)
        if not dbs:
            raise lifecycle.LifecycleError("no warehouse found to back up")
        for db in dbs:
            rec = lifecycle.backup(db, args.to or out / "backups" / db.parent.name, keep=args.keep)
            say(f"data: backed up {db} to {rec['backup']} (sha256 {rec['sha256'][:12]}, {rec['pruned']} pruned)")
        return 0
    if args.cmd == "restore":
        db = args.db or out / "warehouse.db"
        if ask(f"Type restore to replace {db} with {args.backup.name}: ").strip() != "restore":
            say("data: restore cancelled; nothing changed")
            return 1
        rec = lifecycle.restore(args.backup, db)
        for digest in briefs.erased(out):
            tenant = json.loads((out / "brief-owner.json").read_text())
            _erase(db, tenant, digest)
        say(f"data: restored {db}; receipt {_save(out, rec)}")
        return 0
    dbs = _dbs(out, args.db)
    if not dbs:
        raise lifecycle.LifecycleError("no warehouse found")
    if args.cmd == "erase":
        address = ask("Address of the person to erase (not stored, not printed): ")
        if "@" not in address:
            raise lifecycle.LifecycleError("that is not an email address")
        h = email_hash(address)
        briefs.bind(out, args.tenant)
        request = [h, [str(db) for db in dbs]]
        if marker.exists() and json.loads(marker.read_text()) != request:
            raise lifecycle.LifecycleError("finish the previous erasure first")
        briefs.write(marker, request)
        files = briefs.scrub(out, h)
        for db in dbs:
            rec = _erase(db, args.tenant, h)
            rec["packet_files"] = files
            rec["database"] = str(db)
            rows = sum(rec["deleted"].values())
            say(f"data: {db}: {rows} rows erased, 0 remain; receipt {_save(out, lifecycle.seal(rec))}")
        marker.unlink()
        return 0
    # offboard
    revoke: list[dict[str, str]] = []
    for db in dbs:
        conn = warehouse.connect(db)
        try:
            revoke += lifecycle.keys_to_revoke(conn, args.tenant)
        finally:
            conn.close()
    crm_dirs = sorted({db.parent for db in dbs if db.parent.parent == out / "crm"})
    say(f"data: offboarding {args.tenant!r}: {len(dbs)} warehouse(s), {len(crm_dirs)} imported CRM folder(s)")
    if ask(f"Type the business name ({args.tenant}) to delete its data for good: ").strip() != args.tenant:
        say("data: offboarding cancelled; nothing changed")
        return 1
    purged, folders = [], []
    if (out / "brief-owner.json").exists() or not args.db:
        briefs.bind(out, args.tenant)
    if not args.db and (out / "inbound").exists():
        folders.append(lifecycle.delete_folder(out / "inbound"))
    for db in dbs:
        if db.parent in crm_dirs:
            continue
        conn = warehouse.connect(db)
        try:
            purged.append({"database": str(db), **lifecycle.purge_tenant(conn, args.tenant)})
        finally:
            conn.close()
    for d in crm_dirs:
        folders.append(lifecycle.delete_folder(d))
    rec = lifecycle.seal({"action": "offboard", "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                          "tenant": args.tenant, "databases": purged, "folders": folders,
                          "revoke": revoke})  # fmt: skip
    say(f"data: {args.tenant!r} deleted; receipt {_save(out, rec)}")
    if revoke:
        say("data: now revoke these keys at each provider (the values were never stored here):")
        for item in revoke:
            say(f"  {item['provider']}: {item['setting']} (kept in {item['kept_in']})")
    say("data: also revoke the CRM token (HUBSPOT_TOKEN or the Salesforce integration user) and delete backups "
        "in out/backups/")
    return 0


def _erase(db: Path, tenant: str, digest: str) -> dict[str, Any]:
    conn = warehouse.connect(db)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'pending_briefs'").fetchone():
            with conn:
                briefs.cancel(conn, digest)
        return lifecycle.erase_person(conn, tenant, digest)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
