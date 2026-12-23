"""`make crm-import CRM=hubspot|salesforce`: read a real CRM into a fresh warehouse and score its data quality.
`make csv-import FILES="companies.csv contacts.csv"` does the same with CSV files, as `out/crm/csv/`
(`gtm_stack.crm.csv_files`): exports from HubSpot, Salesforce or Clay, or a spreadsheet of leads.

Read-only: the connector's policy has no writes, so nothing in the CRM can change. Settings come from the
environment, never the command line (a token on the command line ends up in shell history):
  HUBSPOT_TOKEN                                         a HubSpot service key (read scopes only)
  SALESFORCE_INSTANCE_URL                               the Salesforce org URL, and either
  SALESFORCE_CLIENT_ID, SALESFORCE_CLIENT_SECRET        a connected app's client-credentials pair, or
  SALESFORCE_ACCESS_TOKEN                               a ready access token (expires within hours)
Writes `out/crm/<crm>/warehouse.db`, the scorecard (`scorecard.md`, `.json`, `.html`), the records behind it
(`proposed_merges.csv` and `records_to_fix.csv`, see `quality.review_lists`) and a run-health record in
`out/health/` (see `run_health`). The out folder is gitignored:
it holds the company's real data. Exits 1 if the import fails; failed data-quality checks are
findings, shown on the scorecard, not a failed run.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.cli import run_health
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import csv_files, csv_send, hubspot, salesforce, sync
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data import briefs, warehouse
from gtm_stack.quality import checks as dq
from gtm_stack.quality import dedupe, review_lists

ROOT = Path(__file__).resolve().parents[3]
# The data-quality targets, as in the demo's audit.
MIN_COMPLETE = 0.98
MAX_DUPLICATE_RATE = 0.01
CRM_FIELDS = ("domain", "name", "segment_id", "region", "employees", "owner_id")
# Real records may leave optional fields empty; completeness counts those, so the schema check only checks types.
ACCOUNT_SCHEMA: dq.Schema = {
    "account_id": str, "domain": str, "name": str, "segment_id": (str, type(None)), "employees": (int, type(None)),
    "region": (str, type(None)), "owner_id": (str, type(None)), "source_ids": str, "merged_into": (str, type(None)),
    "deleted_in_crm_at": (str, type(None)),
}  # fmt: skip
OBJECTS = ("accounts", "contacts", "opportunities")


Tables = Mapping[str, Sequence[Mapping[str, Any]]]


def duplicates(tables: Tables) -> dedupe.Result:
    """Duplicate accounts, keeping the record with the most linked contacts and deals."""
    _, _, weight = review_lists.links(tables["accounts"], tables["contacts"], tables["opportunities"])
    return dedupe.find_duplicates(tables["accounts"], weight)


def suite(tables: Tables, dupes: dedupe.Result) -> dq.SuiteReport:
    """The data-quality checks that apply to a CRM. Signal and billing freshness are left out: a CRM has
    neither feed."""
    accounts = tables["accounts"]
    return dq.run_suite("CRM data quality", [
        dq.completeness(accounts, CRM_FIELDS, min_rate=MIN_COMPLETE),
        *dedupe.duplicate_rates(dupes, len(accounts), max_rate=MAX_DUPLICATE_RATE),
        dq.row_count(accounts, min=1),
        dq.schema_valid_rate(accounts, ACCOUNT_SCHEMA, min_rate=1.0),
        dq.null_rate(accounts, "owner_id", max_rate=0.0),
        *(dq.referential(tables[t], accounts, fk="account_id", pk="account_id", name=f"referential:{t}")
          for t in ("contacts", "opportunities")),
    ])  # fmt: skip


def pull(
    name: str, env: Mapping[str, str], transport: Transport, audit: guard.AuditSink, monitor: Monitor, *,
    mapping: fieldmap.Mapping_ | None = None, since: Mapping[str, str] | None = None,
    sink: Callable[[crm.Import], None] | None = None, sleep: Callable[[float], None] = time.sleep,
) -> crm.Import:
    """Read one CRM with the settings in `env`. Salesforce signs in with the client-credentials flow when a client
    id and secret are set (and again if the token expires mid-run), else uses a ready access token."""
    if name == "hubspot":
        return hubspot.pull(env.get("HUBSPOT_TOKEN", ""), transport=transport, audit=audit, monitor=monitor,
                            mapping=mapping, since=since, sink=sink, sleep=sleep)  # fmt: skip
    url, token, renew = salesforce_access(env, transport, audit, monitor, sleep=sleep)
    return salesforce.pull(url, token, transport=transport, audit=audit, monitor=monitor, mapping=mapping,
                           since=since, renew=renew, sink=sink, sleep=sleep)  # fmt: skip


def recipients(name: str, env: Mapping[str, str], ids: Sequence[str], transport: Transport, audit: guard.AuditSink,
               monitor: Monitor, *, mapping: fieldmap.Mapping_ | None = None,
               sleep: Callable[[float], None] = time.sleep) -> dict[str, crm.Recipient]:  # fmt: skip
    """Contacts' current addresses and opt-outs by CRM id, with the same settings in `env` as `pull`."""
    if name == "hubspot":
        return hubspot.recipients(env.get("HUBSPOT_TOKEN", ""), ids, transport=transport, audit=audit,
                                  monitor=monitor, mapping=mapping, sleep=sleep)  # fmt: skip
    url, token, _ = salesforce_access(env, transport, audit, monitor, sleep=sleep)
    return salesforce.recipients(url, token, ids, transport=transport, audit=audit, monitor=monitor,
                                 mapping=mapping, sleep=sleep)  # fmt: skip


def salesforce_access(env: Mapping[str, str], transport: Transport, audit: guard.AuditSink, monitor: Monitor, *,
                      sleep: Callable[[float], None]) -> tuple[str, str, Callable[[], str] | None]:  # fmt: skip
    """The org's URL, an access token, and how to renew it (None with a ready token)."""
    url = env.get("SALESFORCE_INSTANCE_URL", "")

    def sign_in() -> str:
        return salesforce.sign_in(url, env.get("SALESFORCE_CLIENT_ID", ""), env.get("SALESFORCE_CLIENT_SECRET", ""),
                                  transport=transport, audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip

    renew = sign_in if env.get("SALESFORCE_CLIENT_ID") or env.get("SALESFORCE_CLIENT_SECRET") else None
    return url, renew() if renew is not None else env.get("SALESFORCE_ACCESS_TOKEN", ""), renew


def write_reports(out: Path, title: str, imp: crm.Import, tables: Tables) -> tuple[dq.SuiteReport, str]:
    """Write the scorecard and the two review lists into `out`; returns the report and one line on the lists."""
    dupes = duplicates(tables)
    report = suite(tables, dupes)
    met = sum(r.passed for r in report.results)
    card = f"{title}: {met} of {len(report.results)} checks meet target\n\n{counts_table(imp)}\n{report.to_markdown()}"
    (out / "scorecard.md").write_text(card, encoding="utf-8")
    (out / "scorecard.json").write_text(report.to_json(), encoding="utf-8")
    (out / "scorecard.html").write_text(report.to_html(), encoding="utf-8")
    n = review_lists.write(out, tables["accounts"], tables["contacts"], tables["opportunities"], dupes,
                           now=datetime.now(UTC), mail=imp.mail, clash=imp.clash)  # fmt: skip
    return report, (f"  proposed merges: {n['merge']} to merge, {n['check']} to check first ({review_lists.MERGES}); "
                    f"records to fix: {n['fix']} ({review_lists.FIXES})")  # fmt: skip


def counts_table(imp: crm.Import) -> str:
    rows = "".join(f"| {o} | {imp.counts[o + ':loaded']} | {imp.returned(o) - imp.counts[o + ':loaded']} "
                   f"| {imp.returned(o)} |\n" for o in OBJECTS)  # fmt: skip
    blanked = "\n".join("- " + line.strip() for line in blanked_lines(imp))
    table = f"| Object | Loaded | Skipped | Returned |\n| --- | --- | --- | --- |\n{rows}"
    return table + (f"\nUnreadable values (records loaded with the field empty):\n\n{blanked}\n" if blanked else "")


def blanked_lines(imp: crm.Import) -> list[str]:
    """One line per field with unreadable values: the count and the first record ids, never the values."""
    return [f"  unreadable: {where} in {n} record(s), left empty; fix in the {'file' if imp.crm == 'csv' else 'CRM'}: "
            f"{'' if n <= len(ids) else f'first {len(ids)} of {n}: '}{', '.join(ids)}"
            for where, n in sorted(imp.blanked.items()) for ids in [imp.blanked_ids[where]]]  # fmt: skip


def unproven_lines(imp: crm.Import) -> list[str]:
    """What a person has to do before the signals left out for their source count."""
    n, ids = imp.counts["signals:skipped:source_not_checked"], imp.unproven_ids
    return [f"  signals: {n} left out until a person checks them: their source is not on the company's own website, so "
            "it may be about another company with the same name. Open it; if it is right, type its site in Confirmed "
            f"Source Domain (signal_confirmed). First: {', '.join(ids)}"] if n else []  # fmt: skip


def unreadable(imp: crm.Import) -> dict[str, dict[str, Any]]:
    """For status.json: per field, how many records had an unreadable value and the first record ids."""
    return {where: {"records": n, "first_ids": imp.blanked_ids[where]} for where, n in sorted(imp.blanked.items())}


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None, transport: Transport | None = None,
         say: Callable[[str], None] = print) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce", "csv"))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--files", type=Path, nargs="+", default=[], help="with --crm csv: the files, or a folder of them")
    ap.add_argument("--dates", choices=csv_files.ORDERS, help="with --crm csv: how dates like 03/04/2026 read")
    ap.add_argument("--mapping", type=Path, help="the company's field mapping (TOML)")
    args = ap.parse_args(argv)
    if args.crm != "csv" and (args.files or args.dates):
        ap.error("--files and --dates go with --crm csv")
    out = args.out / "crm" / args.crm
    out.mkdir(parents=True, exist_ok=True)
    db = out / "warehouse.db"
    audit, monitor = guard.ListAudit(), Monitor()
    notes: list[str] = []
    try:
        with sync.lock(out / "sync.lock"), sync.lock(args.out / "exports.lock"):
            if sync.has_history(db, args.crm):
                say(f"crm-import: FAILED: {db.name} is kept by crm-sync (its run history and approved merges); "
                    "use crm-sync --mode full, or another --out")  # fmt: skip
                return 1
            fields = fieldmap.load(args.mapping, args.crm)
            if args.crm == "csv":
                imp, notes = csv_files.pull(args.files, mapping=fields, dates=args.dates)
            else:
                imp = pull(args.crm, os.environ if env is None else env, transport or UrllibTransport(), audit,
                           monitor, mapping=fields)  # fmt: skip
            imp.exclude_contacts(briefs.erased(args.out))
            (out / csv_send.RECORD).unlink(missing_ok=True)
            warehouse.remove(db)
            conn = warehouse.connect(db)
            warehouse.migrate(conn)
            crm.load(conn, imp)
            tables = {t: warehouse.rows(conn, t) for t in OBJECTS}
            conn.close()
            if args.crm == "csv":
                csv_send.remember(out, csv_files.find(args.files), args.mapping, fields, sync.iso(datetime.now(UTC)))
    except (crm.ImportFailed, sync.SyncRefused) as err:
        say(f"crm-import: FAILED: {err}")
        run_health.record(args.out, f"crm-import-{args.crm}", ok=False, monitor=monitor,
                          detail=f"import failed: {err.kind}")  # fmt: skip
        return 1
    except fieldmap.MappingError as err:
        say(f"crm-import: FAILED: {err}")
        return 1
    except Exception as err:
        say(f"crm-import: FAILED: unexpected {type(err).__name__} while reading {args.crm}")
        run_health.record(args.out, f"crm-import-{args.crm}", ok=False, monitor=monitor,
                          detail=f"unexpected {type(err).__name__}")  # fmt: skip
        return 1
    report, lists = write_reports(out, "CSV import" if args.crm == "csv" else "CRM import", imp, tables)
    met = sum(r.passed for r in report.results)
    calls = sum(c["calls"] for c in monitor.calls.values())
    refused = sum(r["decision"] != "allow" for r in audit.records)
    run_health.record(args.out, f"crm-import-{args.crm}", ok=True, monitor=monitor, refused=refused,
                      detail=f"{met} of {len(report.results)} data-quality checks meet target")  # fmt: skip
    say(f"crm-import: {args.crm}: {calls} read calls, {refused} refused")
    for line in notes:
        say(line)
    for o in OBJECTS:
        say(f"  {o}: {imp.counts[o + ':loaded']} loaded of {imp.returned(o)} returned")
    for line in blanked_lines(imp) + unproven_lines(imp):
        say(line)
    for r in report.results:
        say(f"  {'pass' if r.passed else 'FAIL'}  {r.name}: {r.detail}")
    say(lists)
    say(f"crm-import: scorecard written to {out / 'scorecard.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
