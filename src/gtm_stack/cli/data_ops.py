"""`make data ARGS="..."`: back up, restore, erase one person, and offboard a business with a deletion receipt.

    bind --tenant T                               claim an existing single-business export root after verification
    backup [--db PATH] [--to DIR] [--keep N]      a consistent copy of each warehouse with its SHA-256
    restore BACKUP [--db PATH]                    check the backup's SHA-256 and integrity, then put it back where it
                                                  came from, which the backup records
    erase --tenant T [--db PATH ...]              remove one person everywhere (warehouses, a sync's .bak copy and
                                                  rep packets), the lead-check and trigger lists and the
                                                  files given to the page (`make page`) and the regular check, whose
                                                  summary no longer goes to them; their hash
                                                  stays on do-not-email
    offboard --tenant T [--db PATH ...]           list keys to revoke, delete the business's rows, imported CRM
                                                  folders and their inbound and outbound runs, the lead-check and
                                                  trigger lists,
                                                  monthly results, saved write-back and cleanup files,
                                                  files given to the page, the regular check's schedule and files,
                                                  and write a receipt

Without `--db`, every command but `restore` works on `out/warehouse.db` and every imported CRM warehouse
(`out/crm/*/warehouse.db`).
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
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack.cli import crm_watch, regular_state
from gtm_stack.crm import sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.outbound import triggers
from gtm_stack.quality import review_lists
from gtm_stack.revenue import listed

ROOT = Path(__file__).resolve().parents[3]


def _dbs(out: Path, given: Sequence[str], *, with_bak: bool = False) -> list[Path]:
    """The warehouses named, else every one under `out`; `with_bak` adds the copy a sync keeps before a full run."""
    if given:
        return [Path(d) for d in given]
    found = [out / "warehouse.db", *sorted((out / "crm").glob("*/warehouse.db"))]
    if with_bak:
        found += sorted((out / "crm").glob("*/warehouse.db.bak"))
    return [p for p in found if p.is_file()]


def _restore_target(out: Path, backup: Path) -> Path:
    """The warehouse a backup was made from. Never a guess: one with no record of it (an older backup), or made from a
    warehouse outside `out` (a moved folder, another business), needs `--db`."""
    source = lifecycle.backup_source(backup)
    if source is None or not source.is_relative_to(out.resolve()):
        came = f"came from {source}, which is not in {out}" if source else "doesn't say which database it came from"
        example = out / "crm" / "hubspot" / "warehouse.db"
        raise lifecycle.LifecycleError(f"{backup} {came}; add --db with the file to replace, such as --db {example}")
    return source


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
    except (OSError, ValueError, sqlite3.Error) as err:
        say(f"data: FAILED: unexpected {type(err).__name__}; check the warehouse and export files, then run it again")
    return 1


def _locked(args: argparse.Namespace, out: Path, ask: Callable[[str], str], say: Callable[[str], None]) -> int:
    marker = out / "erasing.json"
    if args.cmd == "bind":
        briefs.bind(out, args.tenant, adopt=True)
        say(f"data: {out} belongs to {args.tenant!r}")
        return 0
    if args.cmd != "erase":
        briefs.ready(out)
    if args.cmd == "backup":
        dbs = _dbs(out, args.db)
        if not dbs:
            raise lifecycle.LifecycleError("no warehouse found to back up")
        for db in dbs:
            # One folder per warehouse, under --to too: every warehouse is named warehouse.db, so sharing a folder
            # would mix their backups and prune one's with the other's count.
            rec = lifecycle.backup(db, (args.to or out / "backups") / db.parent.name, keep=args.keep)
            say(f"data: backed up {db} to {rec['backup']} (sha256 {rec['sha256'][:12]}, {rec['pruned']} pruned)")
        return 0
    if args.cmd == "restore":
        db = args.db or _restore_target(out, args.backup)
        if ask(f"Type restore to replace {db} with {args.backup.name}: ").strip() != "restore":
            say("data: restore cancelled; nothing changed")
            return 1
        rec = lifecycle.restore(args.backup, db)
        for digest in sorted(briefs.erased(out)):  # the backup may still hold people erased since it was made
            _erase(db, json.loads((out / "brief-owner.json").read_text(encoding="utf-8")), digest)
        say(f"data: restored {db}; receipt {_save(out, rec)}")
        return 0
    dbs = _dbs(out, args.db, with_bak=args.cmd == "erase")
    leads = out / "lead-check"  # names of people looked into before buying (`make lead-check`)
    seen = out / "triggers"  # what changed at each company, maybe with the page of someone who left (`make triggers`)
    uploads = out / "page-files" / args.tenant  # the CSV files given to the page, with the addresses in them
    drop = out / regular_state.FILES / args.tenant  # the exports left for the regular check
    # Customers' names, from the business's invoices, and the people to contact there (`make slipping`, `win-back`).
    slips = [out / "slipping", out / "win-back"]
    if not dbs and not any(p.is_dir() for p in (leads, uploads, drop, *slips, seen)):
        raise lifecycle.LifecycleError("no warehouse found")
    if regular_state.running(out, args.tenant):
        raise lifecycle.LifecycleError("the regular check is at work: try again in a few minutes")
    if args.cmd == "erase":
        address = ask("Address of the person to erase (not stored, not printed): ")
        if "@" not in address:
            raise lifecycle.LifecycleError("that is not an email address")
        h = email_hash(address)
        briefs.bind(out, args.tenant)
        request = [h, sorted(args.db)]
        if marker.exists() and json.loads(marker.read_text(encoding="utf-8")) != request:
            raise lifecycle.LifecycleError("an earlier erasure is unfinished: repeat it with the same address and --db")
        briefs.write(marker, request)
        briefs.exclude(out, h)
        # Packets first: a file that can't be read refuses the erase before any warehouse changes.
        packets = lifecycle.erase_from_packets(out / "inbound", h, email_hash)
        rec = lifecycle.seal({"action": "erase_packets", "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              "tenant": args.tenant, "person_sha256": h, **packets})  # fmt: skip
        say(f"data: rep packets: {packets['entries_removed']} entries removed from {packets['files_changed']} "
            f"file(s); receipt {_save(out, rec)}")
        _stop(out / "warehouse.db", args.tenant, h, dbs)
        for db in dbs:
            rec = _erase(db, args.tenant, h)
            rec["database"] = str(db)
            rows = sum(rec["deleted"].values())
            say(f"data: {db}: {rows} rows erased, 0 remain; receipt {_save(out, lifecycle.seal(rec))}")
        # Lists contact ids, which can't be traced to a hash: drop the list, and the next import writes it again.
        lists = (review_lists.FIXES, *listed.FILES, *listed.HALVES)
        for stale in sorted({db.parent / name for db in dbs for name in lists}):
            if stale.is_file():
                stale.unlink()
                say(f"data: removed {stale}; delete the person in the CRM too, or the next import brings them back")
        for folder in sorted({db.parent for db in dbs}):
            crm_watch.forget(folder, folder.name, say)
        if leads.is_dir():  # names with no address to match, so all of it goes; the next check writes it again
            lifecycle.delete_folder(leads)
            say(f"data: removed {leads}; delete the person from your lead and proof files too")
        if gone := _forget_changes(out / "warehouse.db", args.tenant):
            say(f"data: {gone} page(s) about this person removed from the trigger database; take them out of your own "
                "files too")
        if seen.is_dir():
            lifecycle.delete_folder(seen)
            say(f"data: removed {seen}; the next make triggers writes it again")
        for folder in (p for p in slips if p.is_dir()):  # a customer can be a person, with no address to match
            lifecycle.delete_folder(folder)
            say(f"data: removed {folder}; if this person is a customer, take them out of your invoice files too")
        if uploads.is_dir():  # whole files, so the next import has to be given ones without this person
            lifecycle.delete_folder(uploads)
            say(f"data: removed {uploads}; take the person out of your own files, then give them to the page again")
        if drop.is_dir():
            lifecycle.delete_folder(drop)
            say(f"data: removed {drop}; take the person out of your own files, then export again before the next "
                "regular check")
        if gone := regular_state.forget(out, args.tenant, h):
            say(f"data: {gone} regular check(s) changed: no summary goes to this person")
        if held := len(list((out / "cleanup").glob("*/*/runs/*"))):
            say(f"data: {held} CRM cleanup(s) in {out / 'cleanup'} are the only record of what was changed, so they "
                "are kept; their files may still name this person until you delete them")
        if held := len(list((out / "load").glob("*/*/runs/*"))):
            say(f"data: {held} file load(s) in {out / 'load'} are the only record of what was added to the CRM, so "
                "they are kept; their files may still name this person until you delete them")
        if held := len(list((out / "backups").rglob("*.db"))):
            say(f"data: {held} backup(s) in {out / 'backups'} are sealed and unchanged; they may still hold this "
                "person until they are pruned (see --keep) or deleted")
        marker.unlink()
        return 0
    # offboard
    if not args.db or (out / "brief-owner.json").exists():
        briefs.bind(out, args.tenant)
    revoke: list[dict[str, str]] = []
    for db in dbs:
        conn = warehouse.connect(db)
        try:
            revoke += lifecycle.keys_to_revoke(conn, args.tenant)
        finally:
            conn.close()
    crm_dirs = sorted({db.parent for db in dbs if db.parent.parent == out / "crm"})
    # Each imported CRM's inbound and outbound runs (plans, rep packets with addresses) go with it.
    crm_dirs += [p for d in list(crm_dirs) for p in (out / "inbound" / d.name, out / "outbound" / d.name)
                 if p.exists()]  # fmt: skip
    # What write-back and cleanups saved, which holds the CRM's own values.
    timed = out / "regular-check" / args.tenant
    crm_dirs += [p for p in (out / "writeback" / args.tenant, out / "cleanup" / args.tenant,
                              out / "load" / args.tenant, uploads, drop, timed) if p.is_dir()]
    if not args.db:  # the whole folder is this business's: sign-up runs whose CRM folder is gone go too
        crm_dirs += [p for p in sorted((out / "inbound").glob("*")) if p.is_dir() and p not in crm_dirs]
        crm_dirs += [p for p in (leads, *slips, seen, out / "results") if p.is_dir()]
    say(f"data: offboarding {args.tenant!r}: {len(dbs)} warehouse(s), {len(crm_dirs)} folder(s) of CRM "
        "data and runs")
    for d in crm_dirs:  # the typed name is not checked against the folders, so show what goes
        what = {"cleanup": "companies we merged", "load": "what we added from its files"}.get(d.parent.name)
        only = f"; it is the only record of {what}, so give the business its copy first" if what else ""
        say(f"  deletes {d}{only}")
    if ask(f"Type the business name ({args.tenant}) to delete its data for good: ").strip() != args.tenant:
        say("data: offboarding cancelled; nothing changed")
        return 1
    purged, folders = [], []
    for db in dbs:
        if db.parent.parent == out / "crm":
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
    if timed in crm_dirs:
        say("data: leave this computer on for an hour: the regular check then removes its timer and the keys it saved")
    say("data: also revoke the CRM token (HUBSPOT_TOKEN or the Salesforce integration user) and delete backups "
        f"in {out / 'backups'}")
    return 0


def _stop(own: Path, tenant: str, digest: str, dbs: Sequence[Path]) -> None:
    """Before anything is erased, note this person's numbers and pages from every CRM copy in the business's own
    database, so a later import that finds them on another record still leaves the person alone."""
    ids = set()
    for db in dbs:
        with closing(warehouse.connect(db)) as conn:
            ids |= lifecycle.person_ids(conn, digest)
    if ids:
        with closing(warehouse.connect(own)) as conn:
            warehouse.migrate(conn)
            lifecycle.stop_ids(conn, tenant, ids)


def _forget_changes(own: Path, tenant: str) -> int:
    if not own.is_file():
        return 0
    with closing(warehouse.connect(own)) as conn:
        warehouse.migrate(conn)
        return triggers.forget(conn, tenant)


def _erase(db: Path, tenant: str, digest: str) -> dict[str, Any]:
    conn = warehouse.connect(db)
    try:
        return lifecycle.erase_person(conn, tenant, digest)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
