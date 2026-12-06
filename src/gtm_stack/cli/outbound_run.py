"""`make outbound-run CRM=hubspot|salesforce`: today's outbound leads from the company's own CRM, as a plan.

Reads the warehouse `crm-sync` keeps (`out/crm/<crm>/warehouse.db`, opened read-only), leaves out records deleted
in the CRM, and runs outbound on the rest: signals and contacts' verified dates from the fields the mapping file
names (`funding_at`, `hiring_at`, `usage_at`, `onchain_at`, `verified_at`; see `gtm_stack.crm.mapping`), and
headcount and funding stage from the business's own enrichment providers (`make integrations`).

Writes `out/outbound/<crm>/plan.json`: ids, scores and the sequence copy, never an email; a lead whose copy fails
the checks is left out and named. Nothing is enrolled,
sent or written to the CRM. Companies the enrichment cache doesn't hold are looked up (paid) only with
`--paid-lookups`; without it, cached answers only, and the run says how many companies that left out.

Exits 1, writing no plan, when no good sync exists or the last one is older than `--max-age-hours`, no enrichment
provider is on, or the list check refuses contacts not verified in 180 days (`--allow-stale` overrides it). Every
printed line is a fixed template plus counts and CRM ids, so no record text reaches a log.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import enrichment, outbound
from gtm_stack.cli import run_health
from gtm_stack.core.client import Monitor, Transport, UrllibTransport
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from gtm_stack.outbound import lists

ROOT = Path(__file__).resolve().parents[3]
DELETABLE = ("accounts", "contacts", "opportunities")


class Refused(RuntimeError):
    """The run stopped before making a plan; the message says what to do."""


def tables(path: Path, crm: str, *, now: datetime, max_age: timedelta) -> dict[str, list[dict[str, Any]]]:
    """This CRM's rows outbound reads, from a synced warehouse, without records deleted in the CRM."""
    if not sync.has_history(path, crm):
        raise Refused(f"no {crm} sync yet: run `make crm-sync CRM={crm}` first")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        last = sync.runs(conn, crm)
        ok = [str(r["finished_at"]) for r in last if r["status"] == "ok"]
        if not ok or now - sync.when(max(ok)) > max_age:
            raise Refused(f"the last good {crm} sync is older than {max_age.total_seconds() / 3600:g} hours "
                          "(or there is none): run `make crm-sync` and check it passes")  # fmt: skip
        out = {t: warehouse.rows(conn, t) for t in (*DELETABLE, "signals", "touches")}
    finally:
        conn.close()
    for t in DELETABLE:
        out[t] = [r for r in out[t] if not r["deleted_in_crm_at"]]
    return out


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce"))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--db", type=Path, help="the integrations database (default: <out>/warehouse.db)")
    ap.add_argument("--tenant", default="default")
    ap.add_argument("--max-age-hours", type=float, default=24.0)
    ap.add_argument("--paid-lookups", action="store_true",
                    help="look up companies the enrichment cache doesn't hold (paid, up to each daily limit)")
    ap.add_argument("--allow-stale", action="store_true",
                    help="let contacts with no verified date in 180 days through (each is named as a warning)")
    args = ap.parse_args(argv)
    monitor, job = Monitor(), f"outbound-run-{args.crm}"
    now = clock()
    integrations = warehouse.connect(args.db or args.out / "warehouse.db")
    try:
        data = tables(args.out / "crm" / args.crm / "warehouse.db", args.crm, now=now,
                      max_age=timedelta(hours=args.max_age_hours))  # fmt: skip
        warehouse.migrate(integrations)
        enricher = enrichment.Enricher(integrations, args.tenant, lambda c: ig.client(
            c, transport=transport or UrllibTransport(), audit=guard.ListAudit(), monitor=monitor, env=env), now=clock)
        if not enricher.order:
            raise Refused("no enrichment provider is on: connect one with `make integrations`")

        def enrich(action: guard.Action, domain: str) -> dict[str, Any] | None:
            try:  # a budget of 0 starts no paid lookup: cached answers only
                return enricher.company(domain, budget=None if args.paid_lookups else 0)
            except enrichment.Unavailable:
                return None

        try:
            result = outbound.build_leads(data, enrich, now=now, allow_stale=args.allow_stale)
        except lists.StaleList as err:
            raise Refused(f"{err} (map `verified_at` in the mapping file, or pass --allow-stale)") from None
    except Refused as err:
        say(f"outbound-run: refused: {err}")
        run_health.record(args.out, job, ok=False, monitor=monitor)
        return 1
    finally:
        integrations.close()
    # A lead whose copy fails the checks (a very long or empty company name) is kept out of the plan and named.
    names = {a["account_id"]: a["name"] for a in data["accounts"]}
    bad = [lead.account_id for lead in result.leads
           if not all(c.passed for c in outbound.check_copy(lead, names[lead.account_id]))]  # fmt: skip
    plan = outbound.plan(result, outbound.Synced(0, 0))
    plan["leads"] = [p for p in plan["leads"] if p["account_id"] not in bad]
    plan |= {"crm": args.crm, "made_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "copy_failed": bad}
    folder = args.out / "outbound" / args.crm
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    c = result.counts
    say(f"outbound-run: {args.crm}: {c['signals']} signals, {len(plan['leads'])} leads, nothing enrolled or sent")
    say("  " + ", ".join(f"{k} {c[k]}" for k in outbound.COUNTS if c[k] and k != "qualified"))
    skipped = sum(enricher.skipped.values())
    if skipped and not args.paid_lookups:
        say(f"  {skipped} companies not in the enrichment cache were left out; --paid-lookups looks them up")
    elif skipped or enricher.failures:
        say(f"  enrichment: {skipped} lookups not sent (daily limit), {sum(enricher.failures.values())} failed")
    for w in result.warnings:
        say(f"  warning: {w}")
    for a in bad:
        say(f"  left out: account {a}: its sequence fails the copy checks")
    run_health.record(args.out, job, ok=True, monitor=monitor)
    say(f"outbound-run: plan written to {folder / 'plan.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
