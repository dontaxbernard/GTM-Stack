"""`make crm-import CRM=hubspot|salesforce`: read a real CRM into a fresh warehouse and score its data quality.

Read-only: the connector's policy has no writes, so nothing in the CRM can change. Settings come from the
environment, never the command line (a token on the command line ends up in shell history):
  HUBSPOT_TOKEN                                         a HubSpot service key (read scopes only)
  SALESFORCE_INSTANCE_URL, SALESFORCE_ACCESS_TOKEN      a Salesforce org URL and access token
Writes `out/crm/<crm>/warehouse.db` and the scorecard (`scorecard.md`, `.json`, `.html`), and a run-health record
in `out/health/` (see `run_health`). The out folder is
gitignored: it holds the company's real data. Exits 1 if the import fails; failed data-quality checks are
findings, shown on the scorecard, not a failed run.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.cli import run_health
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import hubspot, salesforce
from gtm_stack.data import warehouse
from gtm_stack.quality import checks as dq
from gtm_stack.quality import dedupe

ROOT = Path(__file__).resolve().parents[3]
# The data-quality targets, as in the demo's audit.
MIN_COMPLETE = 0.98
MAX_DUPLICATE_RATE = 0.01
CRM_FIELDS = ("domain", "name", "segment_id", "region", "employees", "owner_id")
# Real records may leave optional fields empty; completeness counts those, so the schema check only checks types.
ACCOUNT_SCHEMA: dq.Schema = {
    "account_id": str, "domain": str, "name": str, "segment_id": (str, type(None)), "employees": (int, type(None)),
    "region": (str, type(None)), "owner_id": (str, type(None)), "source_ids": str, "merged_into": (str, type(None)),
}  # fmt: skip
OBJECTS = ("accounts", "contacts", "opportunities")


def suite(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> dq.SuiteReport:
    """The data-quality checks that apply to a CRM. Signal and billing freshness are left out: a CRM has
    neither feed."""
    accounts = tables["accounts"]
    dupes = dedupe.find_duplicates(accounts)
    return dq.run_suite("CRM data quality", [
        dq.completeness(accounts, CRM_FIELDS, min_rate=MIN_COMPLETE),
        *dedupe.duplicate_rates(dupes, len(accounts), max_rate=MAX_DUPLICATE_RATE),
        dq.row_count(accounts, min=1),
        dq.schema_valid_rate(accounts, ACCOUNT_SCHEMA, min_rate=1.0),
        dq.null_rate(accounts, "owner_id", max_rate=0.0),
        dq.referential(tables["contacts"], accounts, fk="account_id", pk="account_id"),
        dq.referential(tables["opportunities"], accounts, fk="account_id", pk="account_id"),
    ])  # fmt: skip


def pull(
    name: str, env: Mapping[str, str], transport: Transport, audit: guard.AuditSink, monitor: Monitor
) -> crm.Import:
    if name == "hubspot":
        return hubspot.pull(env.get("HUBSPOT_TOKEN", ""), transport=transport, audit=audit, monitor=monitor)
    return salesforce.pull(env.get("SALESFORCE_INSTANCE_URL", ""), env.get("SALESFORCE_ACCESS_TOKEN", ""),
                           transport=transport, audit=audit, monitor=monitor)  # fmt: skip


def counts_table(imp: crm.Import) -> str:
    rows = "".join(f"| {o} | {imp.counts[o + ':loaded']} | {imp.returned(o) - imp.counts[o + ':loaded']} "
                   f"| {imp.returned(o)} |\n" for o in OBJECTS)  # fmt: skip
    return f"| Object | Loaded | Skipped | Returned |\n| --- | --- | --- | --- |\n{rows}"


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None, transport: Transport | None = None,
         say: Callable[[str], None] = print) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce"))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    args = ap.parse_args(argv)
    out = args.out / "crm" / args.crm
    audit, monitor = guard.ListAudit(), Monitor()
    try:
        imp = pull(args.crm, os.environ if env is None else env, transport or UrllibTransport(), audit, monitor)
    except crm.ImportFailed as err:
        say(f"crm-import: FAILED: {err}")
        run_health.record(args.out, f"crm-import-{args.crm}", ok=False, monitor=monitor,
                          detail=f"import failed: {err.kind}")  # fmt: skip
        return 1
    except Exception as err:
        say(f"crm-import: FAILED: unexpected {type(err).__name__} while reading {args.crm}")
        run_health.record(args.out, f"crm-import-{args.crm}", ok=False, monitor=monitor,
                          detail=f"unexpected {type(err).__name__}")  # fmt: skip
        return 1
    out.mkdir(parents=True, exist_ok=True)
    db = out / "warehouse.db"
    db.unlink(missing_ok=True)
    conn = warehouse.connect(db)
    warehouse.migrate(conn)
    crm.load(conn, imp)
    tables = {t: warehouse.rows(conn, t) for t in OBJECTS}
    conn.close()
    report = suite(tables)
    met = sum(r.passed for r in report.results)
    card = f"CRM import: {met} of {len(report.results)} checks meet target\n\n{counts_table(imp)}\n" \
           f"{report.to_markdown()}"
    (out / "scorecard.md").write_text(card, encoding="utf-8")
    (out / "scorecard.json").write_text(report.to_json(), encoding="utf-8")
    (out / "scorecard.html").write_text(report.to_html(), encoding="utf-8")
    calls = sum(c["calls"] for c in monitor.calls.values())
    refused = sum(r["decision"] != "allow" for r in audit.records)
    run_health.record(args.out, f"crm-import-{args.crm}", ok=True, monitor=monitor, refused=refused,
                      detail=f"{met} of {len(report.results)} data-quality checks meet target")  # fmt: skip
    say(f"crm-import: {args.crm}: {calls} read calls, {refused} refused")
    for o in OBJECTS:
        say(f"  {o}: {imp.counts[o + ':loaded']} loaded of {imp.returned(o)} returned")
    for r in report.results:
        say(f"  {'pass' if r.passed else 'FAIL'}  {r.name}: {r.detail}")
    say(f"crm-import: scorecard written to {out / 'scorecard.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
