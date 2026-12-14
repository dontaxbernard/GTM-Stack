"""`make outbound-run CRM=hubspot|salesforce`: today's outbound leads from the company's own CRM, as a plan.

Reads the warehouse `crm-sync` keeps (`out/crm/<crm>/warehouse.db`, opened read-only), leaves out records deleted
in the CRM, and runs outbound on the rest: signals and contacts' verified dates from the fields the mapping file
names (`funding_at`, `hiring_at`, `usage_at`, `onchain_at`, `verified_at`; see `gtm_stack.crm.mapping`), and
headcount and funding stage from the business's own enrichment providers (`make integrations`).

Writes `out/outbound/<crm>/plan.json`: ids, scores and the sequence copy, never an email; a lead whose copy fails
the checks is left out and named. Nothing is enrolled,
sent or written to the CRM. Companies the enrichment cache doesn't hold are looked up (paid) only with
`--paid-lookups`, and only those that would become a lead if they fit; without it, cached answers only.

Exits 1, writing no plan and paying for nothing, when no good sync exists or the last one is older than
`--max-age-hours`, the synced data holds no signals (none mapped), no enrichment provider is on, or the list check
refuses contacts not verified in 180 days (`--allow-stale` overrides it). Every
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
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.outbound import lists

ROOT = Path(__file__).resolve().parents[3]
DELETABLE = ("accounts", "contacts", "opportunities")
FITS = {"headcount": 100, "funding_stage": "series_a"}  # the best fit there is (see scoring.fit_timing)


class Refused(RuntimeError):
    """The run stopped before making a plan; the message says what to do."""


def live_tables(path: Path, crm: str, extra: Sequence[str], *, now: datetime,
                max_age: timedelta) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
    """Accounts, contacts, opportunities and the `extra` tables from a synced warehouse, opened read-only, without
    records deleted in the CRM. Refused when no good sync is newer than `max_age`. Inbound reads the same way."""
    if not sync.has_history(path, crm):
        raise Refused(f"no {crm} sync yet: run `make crm-sync CRM={crm} MAPPING=<your mapping file>` first")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        last = sync.runs(conn, crm)
        ok = [str(r["finished_at"]) for r in last if r["status"] == "ok"]
        if not ok or now - sync.when(max(ok)) > max_age:
            raise Refused(f"the last good {crm} sync is older than {max_age.total_seconds() / 3600:g} hours "
                          f"(or there is none): run `make crm-sync CRM={crm} MAPPING=<your mapping file>` and check "
                          "it passes")  # fmt: skip
        if sync.needs_recovery(conn, crm):
            raise Refused(f"incomplete {crm} sync: run a successful full sync before planning")
        out = {t: warehouse.rows(conn, t) for t in (*DELETABLE, *extra)}
    finally:
        conn.close()
    for t in DELETABLE:
        out[t] = [r for r in out[t] if not r["deleted_in_crm_at"]]
    return out


def tables(path: Path, crm: str, *, now: datetime, max_age: timedelta) -> dict[str, list[dict[str, Any]]]:
    """This CRM's rows outbound reads; refused when it holds no signals (none mapped)."""
    out = live_tables(path, crm, ("signals", "touches"), now=now, max_age=max_age)
    live = {a["account_id"] for a in out["accounts"]}
    out["signals"] = [s for s in out["signals"] if s["account_id"] in live]
    if not out["signals"]:
        raise Refused(f"no buying signals in the synced {crm} data: name your signal date fields (funding_at, "
                      "hiring_at, usage_at, onchain_at) in the mapping file, then run `make crm-sync "
                      f"CRM={crm} MAPPING=<your mapping file>` (runbook section 3b)")  # fmt: skip
    return out


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         transport: Transport | None = None, say: Callable[[str], None] = print,
         clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--crm", required=True, choices=("hubspot", "salesforce"))
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--db", type=Path, help="the integrations database (default: <out>/warehouse.db)")
    ap.add_argument("--tenant", default="default")
    ap.add_argument("--max-age-hours", type=float, default=24.0, help="refuse a sync older than this")
    ap.add_argument("--paid-lookups", action="store_true",
                    help="look up companies the enrichment cache doesn't hold (paid, up to each daily limit)")
    ap.add_argument("--allow-stale", action="store_true",
                    help="let contacts with no verified date in 180 days through (each is named as a warning)")
    args = ap.parse_args(argv)
    monitor, job = Monitor(), f"outbound-run-{args.crm}"
    now = clock()
    integrations = warehouse.connect(args.db or args.out / "warehouse.db")
    try:
        folder = args.out / "crm" / args.crm
        folder.mkdir(parents=True, exist_ok=True)
        with sync.lock(folder / "sync.lock"), sync.lock(args.out / "exports.lock"):
            briefs.ready(args.out)
            if (args.out / "brief-owner.json").exists():
                briefs.bind(args.out, args.tenant)
            data = tables(folder / "warehouse.db", args.crm, now=now, max_age=timedelta(hours=args.max_age_hours))
        warehouse.migrate(integrations)
        enricher = enrichment.Enricher(integrations, args.tenant, lambda c: ig.client(
            c, transport=transport or UrllibTransport(), audit=guard.ListAudit(), monitor=monitor, env=env), now=clock)
        if not enricher.order:
            raise Refused("no enrichment provider is on: connect one with `make integrations`")

        try:
            # Before anything is paid for: the leads there would be if every company fit. A stale contact among
            # them refuses the run here, and only their companies are worth a paid lookup.
            maybe = outbound.build_leads(data, lambda action, domain: FITS, now=now, allow_stale=args.allow_stale)
        except lists.StaleList as err:
            raise Refused(str(err).rpartition(": verify")[0] + ": name the field holding each contact's verified "
                          "date (verified_at) in the mapping file, or add ARGS=--allow-stale") from None  # fmt: skip
        worth = {a["domain"] for a in data["accounts"] if a["account_id"] in {m.account_id for m in maybe.leads}}

        def enrich(action: guard.Action, domain: str) -> dict[str, Any] | None:
            try:  # a budget of 0 starts no paid lookup: cached answers only
                return enricher.company(domain, budget=None if args.paid_lookups and domain in worth else 0)
            except enrichment.Unavailable:
                return None

        result = outbound.build_leads(data, enrich, now=now, allow_stale=args.allow_stale)
    except (Refused, sync.Busy, lifecycle.LifecycleError) as err:
        say(f"outbound-run: refused: {err}")
        run_health.record(args.out, job, ok=False, monitor=monitor)
        return 1
    finally:
        integrations.close()
    # A lead whose copy fails the checks (a very long or empty company name) is kept out of the plan and named.
    names = {a["account_id"]: a["name"] for a in data["accounts"]}
    bad = [lead.account_id for lead in result.leads
           if not all(c.passed for c in outbound.check_copy(lead, names[lead.account_id]))]  # fmt: skip
    seen = {s["signal_id"]: s["seen_at"] for s in data["signals"]}
    plan = outbound.plan(result, outbound.Synced(0, 0))
    plan["leads"] = [p | {"signal_seen_at": seen[p["signal_id"]]} for p in plan["leads"] if p["account_id"] not in bad]
    plan["counts"] |= {"qualified": len(plan["leads"]), "copy_failed": len(bad)}
    plan |= {"crm": args.crm, "made_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "copy_failed": bad}
    folder = args.out / "outbound" / args.crm
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    c = result.counts
    say(f"outbound-run: {args.crm}: {c['signals']} signals, {len(plan['leads'])} leads, nothing enrolled or sent")
    if stops := ", ".join(f"{k} {c[k]}" for k in outbound.COUNTS if c[k] and k != "qualified"):
        say(f"  stopped at: {stops}")
    skipped, failed = sum(enricher.skipped.values()), sum(enricher.failures.values())
    if skipped or failed:
        say(f"  enrichment: {skipped} lookups not sent, {failed} failed"
            + ("" if args.paid_lookups else "; cached answers only, ARGS=--paid-lookups sends them (paid)"))
    for w in result.warnings:
        say(f"  warning: {w}")
    for a in bad:
        say(f"  left out: account {a}: its sequence fails the copy checks")
    run_health.record(args.out, job, ok=True, monitor=monitor)
    say(f"outbound-run: plan written to {folder / 'plan.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
