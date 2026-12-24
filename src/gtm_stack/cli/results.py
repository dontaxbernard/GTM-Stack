"""`make results TENANT=<t> CRM=hubspot|salesforce|csv`: one page for the owner on what a month brought in.

    MONTH=2026-12                 which month (default: the last whole one). This month works too, marked as not over
    ARGS="--engine FOLDER"        the business's GTM Engine folder, for which messages won their test. If the Engine
                                  knows the business by another id: --engine-id ID
    ARGS="--name 'Acme Tile'"     the name at the top of the page (default: the business's id)
    ARGS=--made-up                a banner saying the numbers are not real, for practice data

Reads what GTM Stack has already recorded and the last CRM copy, and writes `out/results/<month>.html`. It changes
nothing, sends nothing and calls no one. What nobody measured reads "Not measured", never 0; `outbound.monthly` has what
counts for each number. The page names companies, so the lines printed here hold counts only. Exits 1 when refused, and
an earlier page for that month is left as it was.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gtm_stack.cli import outbound_run
from gtm_stack.crm import csv_send, sync
from gtm_stack.data import briefs, engine_link, lifecycle, warehouse
from gtm_stack.outbound import monthly

ROOT = Path(__file__).resolve().parents[3]
FOLDER = "results"
ANY_AGE = timedelta(days=36_500)  # an old copy is still shown, with its date and "At least"


def crm_copy(folder: Path, crm: str, now: datetime) -> tuple[Mapping[str, monthly.Rows], datetime] | str:
    """The CRM copy's rows and when they were read, or why there are none."""
    try:
        tables = outbound_run.live_tables(folder / "warehouse.db", crm, (), now=now, max_age=ANY_AGE)
    except outbound_run.Refused:
        how = "make csv-import" if crm == "csv" else f"make crm-sync CRM={crm}"
        return f"there is no complete copy of the CRM: run {how}"
    if crm == "csv":
        return tables, sync.when(str((csv_send.last(folder) or {})["made_at"]))
    conn = sqlite3.connect(f"{(folder / 'warehouse.db').resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        # From when the read began: a change made while it ran may not be in it.
        return tables, sync.when(max(str(r["started_at"]) for r in sync.runs(conn, crm) if r["status"] == "ok"))
    finally:
        conn.close()


def make(args: argparse.Namespace, month: monthly.Month, now: datetime) -> tuple[monthly.Report, Path]:
    decisions = (engine_link.read_tests(args.engine.expanduser(), args.engine_id or args.tenant) if args.engine
                 else "no GTM Engine folder was given")  # fmt: skip
    copy = crm_copy(args.out / "crm" / args.crm, args.crm, now)
    conn = warehouse.connect(args.out / "warehouse.db")
    try:
        warehouse.migrate(conn)
        report = monthly.build(conn, args.tenant, args.crm, month, now, copy=copy, decisions=decisions)
    finally:
        conn.close()
    folder = args.out / FOLDER
    folder.mkdir(exist_ok=True)
    path, partial = folder / f"{month.first:%Y-%m}.html", folder / f"{month.first:%Y-%m}.partial"
    partial.write_text(monthly.to_html(report, args.name or args.tenant, made_up=args.made_up), encoding="utf-8")
    partial.replace(path)
    return report, path


def main(argv: Sequence[str] | None = None, *, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--crm", choices=("hubspot", "salesforce", "csv"), required=True)
    ap.add_argument("--month", default="")
    ap.add_argument("--engine", type=Path)
    ap.add_argument("--engine-id")
    ap.add_argument("--name")
    ap.add_argument("--made-up", action="store_true")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    args = ap.parse_args(argv)
    now = clock()
    try:
        month = monthly.month_of(args.month, now)
    except ValueError as err:
        ap.error(str(err))
    args.out.mkdir(parents=True, exist_ok=True)
    try:
        with sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            briefs.bind(args.out, args.tenant)
            report, path = make(args, month, now)
    except (engine_link.EngineLinkError, lifecycle.LifecycleError, sync.Busy) as err:
        say(f"results: refused: {err}")
        return 1
    except (OSError, sqlite3.Error, warehouse.MigrationError) as err:
        say(f"results: refused: unexpected {type(err).__name__}; check the out folder and the disk, then run it again")
        return 1
    for label, f in (("records fixed", report.fixed), ("meetings booked", report.meetings),
                     ("new deals", report.new_deals), ("won", report.won), ("deals revived", report.revived),
                     ("winning messages", report.winners)):  # fmt: skip
        say(f"  {label}: {f}" + (f" ({f.why})" if f.why else ""))
    say(f"results: {month.first:%B %Y} written to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
