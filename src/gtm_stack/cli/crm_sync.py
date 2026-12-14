"""`make crm-sync CRM=hubspot|salesforce`: keep a warehouse current with a real CRM, read-only, on a schedule.

Run it from a scheduler (cron, launchd, a private CI): the first run reads everything, later runs read only what
changed, and a full run every `--full-every-hours` removes records deleted in the CRM. Settings come from the
environment, as for `crm-import` (see `gtm_stack.cli.crm_import`). An optional mapping file names the company's
own fields, including those Clay fills in the CRM (`--mapping`, see `gtm_stack.crm.mapping`).

Writes `out/crm/<crm>/warehouse.db` (kept between runs), `scorecard.md` / `.json` / `.html` and `status.json`.
`status.json` is the contract for a monitor: every run writes it, with `last_ok_at` and `stale` (the last good
sync is older than `--max-age-hours`, or there is none); alert on `stale`, and on `at` itself going old, which
means runs stopped. Exits 1 when the run fails or another run holds the lock; failed data-quality checks are
findings on the scorecard, not a failed run. Every printed line is a fixed template plus numbers and names from
the mapping file, so no record text reaches a log.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.cli import crm_import
from gtm_stack.core.client import Monitor, Request, Response, Transport, UrllibTransport
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm import sync
from gtm_stack.data import briefs, warehouse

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
    ap.add_argument("--max-age-hours", type=float, default=3.0,
                    help="older than this, the last good sync is stale (about twice the schedule)")
    ap.add_argument("--allow-large-delete", action="store_true",
                    help="let a full run remove more than a tenth of a table (after checking the token's access)")
    args = ap.parse_args(argv)
    out = args.out / "crm" / args.crm
    out.mkdir(parents=True, exist_ok=True)
    status = _Status(out, args.crm, timedelta(hours=args.max_age_hours))

    def fail(detail: str) -> int:
        say(f"crm-sync: FAILED: {detail}")
        status.write("failed", clock(), detail=detail)
        return 1

    try:
        fields = fieldmap.load(args.mapping, args.crm)
    except fieldmap.MappingError as err:
        return fail(str(err))
    audit, monitor = guard.ListAudit(), Monitor()
    environ = os.environ if env is None else env
    wire = _ServerClock(transport or UrllibTransport())

    def pull(since: Mapping[str, str] | None, sink: Callable[[crm.Import], None]) -> crm.Import:
        return crm_import.pull(args.crm, environ, wire, audit, monitor, mapping=fields, since=since, sink=sink,
                               sleep=sleep)  # fmt: skip

    try:
        with sync.lock(out / "sync.lock"), sync.lock(args.out / "exports.lock"):
            conn = warehouse.connect(out / "warehouse.db")
            conn.execute("PRAGMA journal_mode = WAL")  # readers (the other builds) never wait on a sync's writes
            try:
                result = _run(conn, args, pull, clock, fields.digest(), lambda: wire.first)
                tables = {t: [r for r in warehouse.rows(conn, t) if r["deleted_in_crm_at"] is None] for t in OBJECTS}
                full_at = sync.last_full(conn, args.crm)
            finally:
                conn.close()
    except sync.Busy as err:  # the run holding the lock writes the status file; this one leaves it alone
        say(f"crm-sync: FAILED: {err}")
        return 1
    except (sync.SyncRefused, crm.ImportFailed) as err:
        return fail(str(err))
    except Exception as err:
        return fail(f"unexpected {type(err).__name__} while reading {args.crm}")
    report = crm_import.suite(tables)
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
            f"{result.deleted.get(o, 0)} marked deleted")  # fmt: skip
    if result.imp.returned("signals"):
        say(f"  signals: {result.imp.counts['signals:loaded']} loaded, "
            f"{result.imp.counts['signals:skipped:bad_date']} skipped (not a date, or a future one)")  # fmt: skip
    silent = fields.silent({o: result.imp.returned(o) for o in OBJECTS})
    for f, p in silent:
        say(f"  mapping: {f} property {p} gave no value in any record; check its name and the token's access")
    for r in report.results:
        say(f"  {'pass' if r.passed else 'FAIL'}  {r.name}: {r.detail}")
    # Deletes reach the warehouse only through a good full run; refused ones leave incremental runs green.
    now = clock()
    deletes_stale = full_at is None or now - sync.when(full_at) > 2 * timedelta(hours=args.full_every_hours)
    if deletes_stale:
        say("  deletes: no good full run for two cycles, so records deleted in the CRM are still here; see the "
            "last failed run")  # fmt: skip
    status.write("ok", now, mode=result.mode, checks_met=met, checks=len(report.results),
                 silent_properties=[p for _, p in silent], last_full_ok_at=full_at,
                 deletes_stale=deletes_stale)  # fmt: skip
    say(f"crm-sync: scorecard written to {out / 'scorecard.md'}")
    return 0


def _run(conn: sqlite3.Connection, args: argparse.Namespace, pull: sync.Puller, clock: Callable[[], datetime],
         mapping_id: str, server_time: Callable[[], datetime | None]) -> sync.Result:  # fmt: skip
    warehouse.migrate(conn)
    return sync.run(conn, args.crm, pull, mode=args.mode, full_every=timedelta(hours=args.full_every_hours),
                    allow_large_delete=args.allow_large_delete, mapping_id=mapping_id,
                    excluded=frozenset(briefs.erased(args.out)),
                    backup_to=args.out / "crm" / args.crm / "warehouse.db.bak", server_time=server_time,
                    clock=clock)  # fmt: skip


class _ServerClock:
    """A transport that notes the CRM's clock from its first reply's `Date` header."""

    def __init__(self, inner: Transport) -> None:
        self.inner = inner
        self.first: datetime | None = None

    def send(self, request: Request, timeout: float) -> Response:
        response = self.inner.send(request, timeout)
        if self.first is None:
            date = {k.lower(): v for k, v in response.headers.items()}.get("date", "")
            with contextlib.suppress(TypeError, ValueError):  # no readable Date: the check is skipped, not the run
                self.first = parsedate_to_datetime(date).astimezone(UTC)
        return response


class _Status:
    """`status.json`: the last run's outcome, when the last good sync finished and whether that is stale. Fixed
    messages, numbers and mapping names only."""

    def __init__(self, out: Path, name: str, max_age: timedelta) -> None:
        self.path, self.name, self.max_age = out / "status.json", name, max_age

    def write(self, status: str, at: datetime, **extra: object) -> None:
        last = at if status == "ok" else self._last_ok()
        body = {"crm": self.name, "status": status, "at": sync.iso(at),
                "last_ok_at": sync.iso(last) if last else None,
                "stale": last is None or at - last > self.max_age, **extra}  # fmt: skip
        self.path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")

    def _last_ok(self) -> datetime | None:
        try:
            last = json.loads(self.path.read_text(encoding="utf-8")).get("last_ok_at")
            return sync.when(last) if isinstance(last, str) else None
        except (OSError, ValueError, AttributeError):
            return None


if __name__ == "__main__":
    sys.exit(main())
