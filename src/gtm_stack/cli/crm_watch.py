"""`make crm-watch CRM=hubspot|salesforce|csv`: what went wrong in the CRM since the last check, before it piles up.

Reads the copy that `crm-sync`, `crm-import` or `csv-import` left in `out/crm/<crm>/`, so run it after one of them
(docs/crm-watch.md).
It finds and lists; it never changes the CRM, and has no way to. The first check is the starting point: what it finds is
counted, not called new. Every later one writes `new_problems.csv`, the problems first seen in the last `--days` days,
so running it twice hides nothing.

It refuses, and remembers nothing, when the answer could be wrong: the last read failed or stopped part-way, is older
than `--max-age-hours`, or so much changed at once that the tool probably lost sight of a field. Exits 1 then; problems
found are findings, not a failed run. Printed lines hold counts only. Each run leaves a health record (`run_health`).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gtm_stack.cli import crm_import, run_health
from gtm_stack.core.client import Monitor
from gtm_stack.crm import csv_send, sync
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.quality import new_problems as watch
from gtm_stack.quality import review_lists

STATE, NEW = "last_check.json", "new_problems.csv"
DEFAULT_OUT = crm_import.ROOT / "out"


def _read_again(folder: Path, name: str) -> str:
    """The whole command, with the business's folder when it has its own."""
    out = folder.parent.parent
    args = "" if out == DEFAULT_OUT else f'="--out {out}"'
    if name == "csv":
        return 'run make csv-import FILES="..."' + (f" IMPORT_ARGS{args}" if args else "") + " again"
    return f"run make crm-sync CRM={name}" + (f" SYNC_ARGS{args}" if args else "") + " (or crm-import) again"


def last_read(conn: sqlite3.Connection, folder: Path, name: str) -> tuple[str, str]:
    """When the copy was last read from the CRM, whole, and the field mapping it was read with."""
    again = _read_again(folder, name)
    if sync.has_history(folder / "warehouse.db", name):
        row = conn.execute("SELECT finished_at, mapping FROM crm_sync_runs WHERE crm = ? AND status = 'ok' "
                           "ORDER BY rowid DESC LIMIT 1", (name,)).fetchone()  # fmt: skip
        if row is None or sync.needs_recovery(conn, name):
            raise watch.Refused("bad_read", f"the last read of the CRM failed or stopped part-way; {again}")
        return row[0], row[1]
    record = csv_send.last(folder)
    if record is None:
        raise watch.Refused("bad_read", f"the last import didn't finish; {again}")
    return record["made_at"], record["fields"]


def load(folder: Path) -> watch.State | None:
    """What the last check kept, or None before the first. A file that was cut short or edited is refused: read as it
    is, it could make old problems look new, or hide new ones."""
    path = folder / STATE
    if not path.exists():
        return None
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        state = None
    if not isinstance(state, dict) or lifecycle.seal(state) != state or state.get("version") != watch.VERSION:
        raise watch.Refused("bad_last_check", f"{path} is damaged or from another version, so there is nothing to "
                            "compare with")  # fmt: skip
    return state


def forget(folder: Path, name: str, say: Callable[[str], None]) -> None:
    """After a person is erased: drop what is kept about any contact the warehouse no longer has, and the lists. With
    a file or a copy of the CRM that can't be read whole, nobody can say whose entries those are, so all of it goes."""
    for file in (folder / NEW, folder / (NEW + ".partial"), (folder / STATE).with_suffix(".partial")):
        file.unlink(missing_ok=True)
    if not (folder / STATE).exists():
        return
    conn = warehouse.connect(folder / "warehouse.db")
    try:
        state = load(folder) or {}
        last_read(conn, folder, name)
        left = set(watch.contact_keys(warehouse.rows(conn, "contacts")).values())
    except watch.Refused:
        (folder / STATE).unlink()
        say(f"data: removed {folder / STATE}, which can't be told apart from this person; the next crm-watch is a "
            "first check again")  # fmt: skip
        return
    finally:
        conn.close()
    kept = [f for f in state["open"] if f[0] != "contact" or f[1] in left]
    briefs.write(folder / STATE, lifecycle.seal(state | {"open": kept}))


def _with(args: argparse.Namespace, flag: str) -> str:
    """How to run this same check with one more flag."""
    folder = "" if args.out == DEFAULT_OUT else f"--out {args.out} "
    return f'make crm-watch CRM={args.crm} ARGS="{folder}{flag}"'


def _source(folder: Path, name: str) -> str:
    """Says whether two CSV imports read the same files; a CRM read again is never the same."""
    return csv_send.fingerprint(folder) if name == "csv" else ""


def _check(args: argparse.Namespace, folder: Path, now: datetime, say: Callable[[str], None]) -> None:
    db = folder / "warehouse.db"
    if not db.is_file():
        raise watch.Refused("no_copy", f"there is no copy of the CRM in {folder} yet; import or sync it first")
    try:
        last = load(folder)
    except watch.Refused as err:
        if not args.start_over:
            raise watch.Refused(err.kind, f"{err}; to make today the starting point: {_with(args, '--start-over')}"
                                ) from None  # fmt: skip
        last = None
    history = last["history"] if last else {}  # what was fixed stays counted when the comparison starts over
    if args.start_over:
        last = None
    conn = warehouse.connect(db)
    try:
        read_at, mapping_id = last_read(conn, folder, args.crm)
        tables = {t: [r for r in warehouse.rows(conn, t) if r["deleted_in_crm_at"] is None]
                  for t in crm_import.OBJECTS}  # fmt: skip
    finally:
        conn.close()
    age = now - sync.when(read_at)
    if age > timedelta(hours=args.max_age_hours):
        raise watch.Refused("old_copy", f"the CRM was last read {age.total_seconds() / 3600:.0f} hours ago, so new "
                            f"problems would be missed; {_read_again(folder, args.crm)}")  # fmt: skip
    if last and read_at < last["data_at"]:
        raise watch.Refused("old_copy", "this copy of the CRM is older than the one last checked (a restored backup?); "
                            f"{_read_again(folder, args.crm)}")  # fmt: skip
    accounts, contacts, deals = (tables[t] for t in crm_import.OBJECTS)
    if not accounts:
        raise watch.Refused("no_companies", "the copy of the CRM holds no companies, so there is nothing to check")
    found = watch.duplicates(accounts)
    today = watch.scan(accounts, contacts, deals, found, now)
    rules_id = watch.rules(mapping_id)
    last = watch.carry(last, today) if last else None
    if last and not args.accept_change:
        try:
            watch.check_sudden(last, today)
        except watch.Refused as err:
            raise watch.Refused(err.kind, f"{err} Nothing was recorded. If the change is real: "
                                f"{_with(args, '--accept-change')}") from None  # fmt: skip
    state = watch.compare(last, today, now=now, data_at=read_at, rules_id=rules_id)
    state |= {"source": _source(folder, args.crm), "history": state["history"] or history}
    start = watch.since(now, args.days)
    people, money, _ = review_lists.links(accounts, contacts, deals)
    lines = watch.rows(state, today, start, accounts=accounts, found=found, people=people, money=money)
    partial = folder / (NEW + ".partial")
    review_lists.save(partial, watch.HEADER, lines)
    partial.replace(folder / NEW)
    briefs.write(folder / STATE, lifecycle.seal(state))  # last: a run cut short before it is simply done again
    _say(args, folder, state, last, len({(x[1], x[2]) for x in lines}), start, say)


def _say(args: argparse.Namespace, folder: Path, state: watch.State, last: watch.State | None, records: int, start: str,
         say: Callable[[str], None]) -> None:  # fmt: skip
    total = watch.count(state)
    everything = f"{review_lists.MERGES} and {review_lists.FIXES}"
    if last is None:
        say(f"crm-watch: {args.crm}: first check. {total} problems are already here ({everything}); from now on, only "
            "what is new is listed")  # fmt: skip
        return
    dupes, fixes = watch.fresh(state, start)
    kinds = Counter(watch.kind(f[2]) for f in fixes)
    done = watch.closed(state, start)
    say(f"crm-watch: {args.crm}: {len(dupes) + len(fixes)} new problems on {records} records in the last {args.days} "
        f"days, {total} problems open in all (copy read {state['data_at']})")  # fmt: skip
    say(f"  new: {len(dupes)} possible duplicate companies, {kinds['missing']} missing details "
        f"({sum(f[4] for f in fixes)} of them filled in before), {kinds['wrong']} other values to check")  # fmt: skip
    say(f"  no longer a problem: {done['fixed']} fixed, {done['gone']} on records no longer in the copy")
    if state["source"] and state["source"] == last["source"]:
        say("  these are the same files as at the last check; for what is new in the CRM, export them again")
    if last["rules"] != state["rules"]:
        say("  the checks or the field mapping changed since the last check, so some of the new ones may be older")
    say(f"  the new ones: {folder / NEW}; everything open: {everything}. Nothing was changed in the CRM")


def _positive(text: str) -> int:
    if not text.isdecimal() or not 0 < int(text) <= watch.HISTORY_DAYS:
        raise argparse.ArgumentTypeError(f"a whole number of days, 1 to {watch.HISTORY_DAYS}")
    return int(text)


def main(argv: Sequence[str] | None = None, *, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce", "csv"))
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--days", type=_positive, default=7, help="list problems first seen in the last N days")
    ap.add_argument("--max-age-hours", type=float, default=48.0, help="refuse a copy of the CRM older than this")
    ap.add_argument("--accept-change", action="store_true",
                    help="record a big sudden change as real (after checking the token and the field mapping)")
    ap.add_argument("--start-over", action="store_true", help="forget the last check and make today the starting point")
    args = ap.parse_args(argv)
    folder = args.out / "crm" / args.crm
    folder.mkdir(parents=True, exist_ok=True)
    failed = ""
    try:
        with sync.lock(folder / "sync.lock"), sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            _check(args, folder, clock(), say)
    except sync.Busy as err:  # the next run repeats it
        say(f"crm-watch: REFUSED: {err}")
        return 1
    except (watch.Refused, lifecycle.LifecycleError) as err:
        say(f"crm-watch: REFUSED: {err}")
        failed = f"check refused: {getattr(err, 'kind', 'unfinished_erasure')}"
    except Exception as err:
        say(f"crm-watch: FAILED: unexpected {type(err).__name__}; read the CRM again, then run it again")
        failed = f"unexpected {type(err).__name__}"
    run_health.record(args.out, f"crm-watch-{args.crm}", ok=not failed, monitor=Monitor(), detail=failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
