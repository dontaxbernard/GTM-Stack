"""`make crm-sync CRM=hubspot|salesforce`: keep a warehouse current with a real CRM, read-only, on a schedule.

Run it from a scheduler (cron, launchd, a private CI): the first run reads everything, later runs read only what
changed, and a full run every `--full-every-hours` removes records deleted in the CRM. Settings come from the
environment, as for `crm-import` (see `gtm_stack.cli.crm_import`). An optional mapping file names the company's
own fields, including those Clay fills in the CRM (`--mapping`, see `gtm_stack.crm.mapping`).

Writes `out/crm/<crm>/warehouse.db` (kept between runs), `scorecard.md` / `.json` / `.html` and `status.json`
for the scheduler or a monitor to read (after a failed run it also says when the last good sync finished and
whether that is older than `--max-age-hours`). Exits 1 when the run fails or another run holds the lock, so the
scheduler's own failure alert fires; failed data-quality checks are findings on the scorecard, not a failed run.
Every printed line is a fixed template plus numbers, so no record text reaches a log.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.cli import crm_import
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from gtm_stack.quality import checks as dq

OBJECTS = crm_import.OBJECTS


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC),
         sleep: Callable[[float], None] = time.sleep) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce"))
    ap.add_argument("--out", type=Path, default=crm_import.ROOT / "out")
    ap.add_argument("--mode", choices=("auto", "full", "incremental"), default="auto")
    ap.add_argument("--mapping", type=Path, help="the company's field mapping (TOML)")
    ap.add_argument("--full-every-hours", type=float, default=24.0)
    ap.add_argument("--max-age-hours", type=float, default=26.0, help="older than this, the last good sync is stale")
    ap.add_argument("--allow-large-delete", action="store_true",
                    help="let a full run remove more than half of a table (after checking the token's access)")
    args = ap.parse_args(argv)
    out = args.out / "crm" / args.crm
    out.mkdir(parents=True, exist_ok=True)
    try:
        fields = fieldmap.load(args.mapping, args.crm)
    except fieldmap.MappingError as err:
        say(f"crm-sync: FAILED: {err}")
        return 1
    audit, monitor = guard.ListAudit(), Monitor()
    environ = os.environ if env is None else env
    wire = transport or UrllibTransport()

    def pull(since: Mapping[str, str] | None, sink: Callable[[crm.Import], None]) -> crm.Import:
        return crm_import.pull(args.crm, environ, wire, audit, monitor, mapping=fields, since=since, sink=sink,
                               sleep=sleep)

    try:
        with sync.lock(out / "sync.lock", now=clock):
            conn = warehouse.connect(out / "warehouse.db")
            try:
                warehouse.migrate(conn)
                result = _run(conn, args, pull, clock, say, out)
                if result is None:
                    return 1
                tables = {t: warehouse.rows(conn, t) for t in OBJECTS}
                ok_runs = [r for r in sync.runs(conn, args.crm) if r["status"] == "ok"]
            finally:
                conn.close()
    except sync.SyncRefused as err:
        say(f"crm-sync: FAILED: {err}")
        return 1
    report = dq.run_suite("CRM data quality", [
        *crm_import.suite(tables).results,
        dq.freshness(ok_runs, "finished_at", max_age=timedelta(hours=args.max_age_hours), now=clock()),
    ])  # fmt: skip
    met = sum(r.passed for r in report.results)
    card = (f"CRM sync ({result.mode}): {met} of {len(report.results)} checks meet target\n\n"
            f"{crm_import.counts_table(result.imp)}\n{report.to_markdown()}")  # fmt: skip
    (out / "scorecard.md").write_text(card, encoding="utf-8")
    (out / "scorecard.json").write_text(report.to_json(), encoding="utf-8")
    (out / "scorecard.html").write_text(report.to_html(), encoding="utf-8")
    calls = sum(c["calls"] for c in monitor.calls.values())
    say(f"crm-sync: {args.crm} {result.mode}: {calls} read calls, "
        f"{sum(r['decision'] != 'allow' for r in audit.records)} refused")  # fmt: skip
    for o in OBJECTS:
        say(f"  {o}: {result.imp.counts[o + ':loaded']} loaded of {result.imp.returned(o)} returned, "
            f"{result.deleted.get(o, 0)} removed")  # fmt: skip
    for r in report.results:
        say(f"  {'pass' if r.passed else 'FAIL'}  {r.name}: {r.detail}")
    _status(out, args.crm, "ok", clock(), mode=result.mode, checks_met=met, checks=len(report.results))
    say(f"crm-sync: scorecard written to {out / 'scorecard.md'}")
    return 0


def _run(conn: sqlite3.Connection, args: argparse.Namespace, pull: sync.Puller, clock: Callable[[], datetime],
         say: Callable[[str], None], out: Path) -> sync.Result | None:  # fmt: skip
    """The sync itself; on failure, say why (a fixed message), write the status file and return None."""
    try:
        return sync.run(conn, args.crm, pull, mode=args.mode, full_every=timedelta(hours=args.full_every_hours),
                        allow_large_delete=args.allow_large_delete, clock=clock)  # fmt: skip
    except (crm.ImportFailed, sync.SyncRefused) as err:
        detail = str(err)
    except Exception as err:
        detail = f"unexpected {type(err).__name__} while reading {args.crm}"
    say(f"crm-sync: FAILED: {detail}")
    now = clock()
    last = max((str(r["finished_at"]) for r in sync.runs(conn, args.crm) if r["status"] == "ok"), default=None)
    stale = last is None or now - sync.when(last) > timedelta(hours=args.max_age_hours)
    _status(out, args.crm, "failed", now, detail=detail, last_ok_at=last, stale=stale)
    return None


def _status(out: Path, name: str, status: str, at: datetime, **extra: object) -> None:
    """`status.json`, for a monitor: the last run's outcome and time. Fixed messages and numbers only."""
    body = {"crm": name, "status": status, "at": sync.iso(at), **extra}
    (out / "status.json").write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
