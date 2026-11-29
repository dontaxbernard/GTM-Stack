"""`make demo`: the whole skeleton end to end on generated sample data, no keys, same numbers every run.

1. audit: generate sample data with planted problems, load the warehouse, run the data-quality suite (led by
   Build 1's metric: CRM completeness and duplicate rate) and prove it finds exactly the planted problems; then
   prove a clean run finds nothing. Writes the scorecard as HTML, JSON and Markdown. `--seed` changes its data.
2. engine: read the engine's sealed plans and lessons into `engine_link` (read-only, fail closed).
3. guard: show the fail-closed decisions for a pretend CRM.
4. eval: run the tiny golden set through a stub system with the mock judge, then the CI gate and drift check.
5. dedupe (Build 1): find the planted duplicate accounts exactly, none in clean data, send each safe merge to
   the CRM through the guard (refused without a person's yes), and write a merge plan that applies nothing.
6. outbound (Build 2): turn fresh signals into owned leads with checked sequences, drop exactly the planted stale
   signals, and refuse every CRM write that has no person's yes.
Exits 1 if any step does not give the expected answer.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import dedupe
import dq_checks as dq
import eval_harness as ev
import gtm_guard as guard
import outbound
import sample_data
import warehouse

ROOT = Path(__file__).resolve().parent.parent
ACCOUNT_SCHEMA: dq.Schema = {
    "account_id": str, "domain": str, "name": str, "segment_id": str, "employees": int, "region": str,
    "owner_id": (str, type(None)), "source_ids": str, "merged_into": (str, type(None)),
}  # fmt: skip


# Build 1's targets: chosen so the planted data misses them and clean data meets them.
MIN_COMPLETE = 0.98
MAX_DUPLICATE_RATE = 0.01
CRM_FIELDS = ("domain", "name", "segment_id", "region", "employees", "owner_id")


def dq_suite(tables: Mapping[str, Sequence[Mapping[str, Any]]], dupes: dedupe.Result) -> dq.SuiteReport:
    now = sample_data.AS_OF
    live = [a for a in tables["accounts"] if not a.get("merged_into")]
    return dq.run_suite("Revenue data quality", [
        dq.completeness(live, CRM_FIELDS, min_rate=MIN_COMPLETE),
        *dedupe.duplicate_rates(dupes, len(live), max_rate=MAX_DUPLICATE_RATE),
        dq.row_count(tables["accounts"], min=1),
        dq.schema_valid_rate(tables["accounts"], ACCOUNT_SCHEMA, min_rate=1.0),
        dq.null_rate(tables["accounts"], "owner_id", max_rate=0.0),
        dq.referential(tables["contacts"], tables["accounts"], fk="account_id", pk="account_id"),
        dq.freshness(tables["signals"], "seen_at", max_age=sample_data.STALE_AFTER, now=now, every_row=True),
        dq.freshness(tables["billing"], "month", max_age=timedelta(days=45), now=now),
    ])  # fmt: skip


def found_vs_planted(
    report: dq.SuiteReport, tables: Mapping[str, Sequence[Any]], key: Mapping[str, list[str]], dupes: dedupe.Result
) -> list[str]:
    """Each planted problem must be found, in exactly the planted amount. Returns the mismatches."""
    by = {r.name: r for r in report.results}
    live = sum(1 for a in tables["accounts"] if not a.get("merged_into"))
    exact = dedupe.score(dupes, key["duplicate_accounts"])
    misses = [] if exact.passed else [f"duplicates: {exact.detail}"]
    expected = {
        "completeness": (live - round(by["completeness"].observed * live), len(key["missing_owner"])),
        "duplicate_rate:if_safe_merges_applied": (sum(m.action == "needs_review" for m in dupes.matches),
                                             sum(k.endswith(":subsidiary") for k in key["duplicate_accounts"])),
        "null_rate:owner_id": (round(by["null_rate:owner_id"].observed * len(tables["accounts"])),
                               len(key["missing_owner"])),
        "referential:account_id->account_id": (by["referential:account_id->account_id"].observed,
                                               len(key["orphan_contacts"])),
        "freshness:seen_at": (by["freshness:seen_at"].observed, len(key["stale_signals"])),
        "freshness:month": (int(not by["freshness:month"].passed), len(key["late_billing"])),
    }  # fmt: skip
    return misses + [f"{name}: found {got:g}, planted {want}" for name, (got, want) in expected.items() if got != want]


def step_audit(out: Path, n_accounts: int, say: Callable[[str], None], seed: int = sample_data.SEED) -> bool:
    # shortcut: audits generated sample data, not a live warehouse, so a failure means a check broke, not that
    # real data got worse; read the real warehouse once Build 3 connects one.
    planted = sample_data.generate(n_accounts, seed=seed)
    sample_data.write_csv(planted, out / "csv")
    sample_data.write_sql(planted, out / "sample.sql")
    db = out / "warehouse.db"
    db.unlink(missing_ok=True)
    conn = warehouse.connect(db)
    warehouse.migrate(conn)
    for name in sample_data.TABLES:
        warehouse.load(conn, name, planted.tables[name])
    tables = {name: warehouse.rows(conn, name) for name in sample_data.TABLES}
    conn.close()
    dupes = dedupe.find_duplicates(tables["accounts"])
    report = dq_suite(tables, dupes)
    misses = found_vs_planted(report, tables, planted.answer_key, dupes)
    clean_tables = sample_data.generate(n_accounts, seed=seed, plants=False).tables
    clean = dq_suite(clean_tables, dedupe.find_duplicates(clean_tables["accounts"]))
    if not misses and clean.passed:
        verdict = "found exactly the planted problems, and clean data passes every check."
    else:
        verdict = "FAILED: " + "; ".join(misses + ([] if clean.passed else ["clean data fails a check"]))
    (out / "scorecard.html").write_text(report.to_html(), encoding="utf-8")
    (out / "scorecard.json").write_text(report.to_json(), encoding="utf-8")
    card = f"Audit result (seed {seed}): {verdict}\n\n{report.to_markdown()}"
    (out / "scorecard.md").write_text(card, encoding="utf-8")
    say(f"audit: {len(tables['accounts'])} accounts, {len(tables['contacts'])} contacts loaded into {db.name}")
    for r in report.results:
        say(f"  {'pass' if r.passed else 'FAIL (planted, expected)'}  {r.name}: {r.detail}")
    say(f"audit: planted problems found exactly: {'yes' if not misses else 'NO ' + '; '.join(misses)}")
    say(f"audit: clean data passes every check: {'yes' if clean.passed else 'NO'}")
    return not misses and not report.passed and clean.passed


def step_engine(out: Path, say: Callable[[str], None]) -> bool:
    from warehouse import engine_link  # here, not at the top: it imports the engine, which the audit must not need

    try:
        links = engine_link.read_engine(ROOT / "fixtures/engine/decisions", ROOT / "fixtures/engine/lessons")
    except engine_link.EngineLinkError as exc:
        say(f"engine: refused: {exc}")
        return False
    conn = warehouse.connect(out / "warehouse.db")
    warehouse.migrate(conn)
    conn.execute("DELETE FROM engine_link")
    warehouse.load(conn, "engine_link", links)
    joined = conn.execute(
        "SELECT COUNT(*) FROM engine_link e JOIN segments s ON s.segment_id = e.segment_id"
    ).fetchone()[0]
    conn.close()
    say(f"engine: {len(links)} sealed arms linked, {joined} joined to a warehouse segment, "
        f"{sum(1 for x in links if x['lesson_id'])} backed by a shared lesson")  # fmt: skip
    return bool(links) and joined == len(links)


def step_guard(say: Callable[[str], None]) -> bool:
    policy = guard.Policy(reads={"crm": frozenset({"get_account"})}, writes={"crm": frozenset({"merge_accounts"})})
    calls = [
        (guard.Action("crm", "get_account", "GET", "https://crm.test/accounts/acc-00001"), guard.Decision.ALLOW),
        (guard.Action("crm", "merge_accounts", "POST", "https://crm.test/merge"), guard.Decision.ASK),
        (guard.Action("crm", "get_account", "DELETE", "https://crm.test/accounts/acc-00001"), guard.Decision.DENY),
        (guard.Action("billing", "get_invoice", "GET", "https://billing.test/inv/1"), guard.Decision.DENY),
        (guard.Action("crm", "export_everything", "GET", "https://crm.test/export"), guard.Decision.DENY),
    ]  # fmt: skip
    ok = True
    for action, want in calls:
        got = guard.decide(action, policy)
        ok &= got.decision is want
        say(f"guard: {action.method} {action.system}.{action.operation} -> {got.decision.value} ({got.rule_id})")
    return ok


def stub_brief(inp: Mapping[str, Any]) -> dict[str, Any]:
    """Stand-in for the Build 4 copilot: answers only from the sources it was given."""
    sources = list(inp.get("sources") or [])
    if not sources:
        return {"summary": "Not enough sourced information to brief this account.", "citations": [], "refused": True}
    return {"summary": f"{inp['account']}: see {sources[0]}.", "citations": sources[:1], "refused": False}


def step_eval(say: Callable[[str], None]) -> bool:
    cases = ev.load_golden(ROOT / "fixtures/eval/golden-v1.json", version="v1")
    checks = [ev.schema_check({"summary": str, "citations": list, "refused": bool}), ev.citations_check()]
    rubric = ev.Rubric("account brief", ("grounded in sources", "names the account"), pass_score=0.7)

    def run(version: str, judge: ev.JudgeProvider) -> ev.EvalReport:
        return ev.run_eval(cases, stub_brief, prompt_version=version, golden_version="v1", judge_provider=judge,
                           checks=checks, rubric=rubric)  # fmt: skip

    expected_refusals = {c.id: 0.0 for c in cases if c.expected.get("refuse")}
    baseline = run("brief-v1", ev.MockJudge(expected_refusals or {}, default=0.9))
    gate = ev.gate(baseline, baseline, min_pass_rate=0.5, max_drop=0.05)
    logged = [r.metrics for r in baseline.results]
    drift = ev.drift(logged, baseline, metrics=ev.METRICS, max_shift=0.2)
    say(f"eval: {len(cases)} golden cases, pass rate {baseline.pass_rate:.0%} (floor 50%), "
        f"gate {'pass' if gate.passed else 'FAIL'}, drift {'none' if drift.passed else 'FOUND'}")  # fmt: skip
    # The gate must block a run that scores under the floor (here, a judge that scores everything low).
    worse = run("brief-v2-bad", ev.MockJudge(default=0.2))
    caught = not ev.gate(worse, baseline, min_pass_rate=0.5, max_drop=0.05).passed
    say(f"eval: a run scoring under the floor is blocked by the gate: {'yes' if caught else 'NO'}")
    return gate.passed and drift.passed and caught


def step_dedupe(out: Path, n_accounts: int, say: Callable[[str], None]) -> bool:
    conn = warehouse.connect(out / "warehouse.db")
    accounts = warehouse.rows(conn, "accounts")
    conn.close()
    planted = json.loads((out / "csv" / "answer_key.json").read_text(encoding="utf-8"))["duplicate_accounts"]
    result = dedupe.find_duplicates(accounts)
    check = dedupe.score(result, planted)
    audit, crm = guard.ListAudit(), dedupe.MockCRM()
    outcome = dedupe.sync(result, guard.guarded(dedupe.POLICY, audit=audit)(crm.merge_accounts))
    merge_plan = dedupe.merge_plan(result, outcome)
    (out / "merge_plan.json").write_text(json.dumps(merge_plan, indent=2) + "\n", encoding="utf-8")
    clean = dedupe.find_duplicates(sample_data.generate(n_accounts, plants=False).tables["accounts"])
    kinds = {k: sum(m.kind == k for m in result.matches) for k in ("spelling", "domain_alias", "subsidiary")}
    safe = sum(m.action == "safe" for m in result.matches)
    say(f"dedupe: found {len(result.matches)} duplicate accounts, planted {len(planted)} "
        f"({', '.join(f'{n} {k}' for k, n in kinds.items())})")
    say(f"dedupe: {safe} safe, {len(result.matches) - safe} need review; plan written to merge_plan.json "
        "(nothing applied)")
    sent = merge_plan["crm_sync"]
    say(f"dedupe: {len(outcome)} safe merges sent to the CRM: {sent['written']} written, {sent['refused']} refused "
        "without a person's yes")
    guarded_ok = (sent["refused"] == safe and not crm.records and len(audit.records) == safe
                  and all(r["decision"] == "deny" and r["rule_id"] == "GG6" for r in audit.records))  # fmt: skip
    say(f"dedupe: found exactly the planted duplicates: {'yes' if check.passed else 'NO ' + check.detail}")
    say(f"dedupe: clean data has no duplicates: {'yes' if not clean.matches else 'NO'}")
    if not guarded_ok:
        say("dedupe: a merge reached the CRM or was not audited as refused: NO")
    return check.passed and not clean.matches and guarded_ok


def step_outbound(out: Path, n_accounts: int, say: Callable[[str], None]) -> bool:
    conn = warehouse.connect(out / "warehouse.db")
    tables = {t: warehouse.rows(conn, t) for t in ("accounts", "contacts", "signals", "opportunities", "touches")}
    conn.close()
    key = json.loads((out / "csv" / "answer_key.json").read_text(encoding="utf-8"))
    audit = guard.ListAudit()
    enrich = guard.guarded(outbound.POLICY, audit=audit)(outbound.MockEnrichment().company)
    crm = outbound.MockCRM()

    def run(tabs: Mapping[str, Sequence[Mapping[str, Any]]]) -> tuple[outbound.Result, bool]:
        result = outbound.build_leads(tabs, enrich, now=sample_data.AS_OF)
        names = {a["account_id"]: str(a.get("name", "")) for a in tabs["accounts"]}
        copy_ok = all(c.passed for lead in result.leads for c in outbound.check_copy(lead, names[lead.account_id]))
        return result, copy_ok

    result, copy_ok = run(tables)
    synced = outbound.sync(result.leads, guard.guarded(outbound.POLICY, audit=audit)(crm.enroll_sequence))
    (out / "outbound_plan.json").write_text(json.dumps(outbound.plan(result, synced), indent=2) + "\n",
                                            encoding="utf-8")  # fmt: skip
    clean, clean_copy = run(sample_data.generate(n_accounts, plants=False).tables)
    c, null_rate = result.counts, result.checks[1]
    unowned = set(key["missing_owner"])
    crm_audit = [r for r in audit.records if r["system"] == "crm"]
    ok = {
        "stale_exact": set(result.stale) == set(key["stale_signals"]),
        "owned": all(lead.owner_id for lead in result.leads)
        and all((lead.owner_source == "round_robin") == (lead.account_id in unowned) for lead in result.leads),
        "copy": copy_ok,
        "enrichment": null_rate.passed,
        "crm": synced.written == 0 and synced.refused == len(result.leads) and not crm.records
        and len(crm_audit) == len(result.leads) and all(r["decision"] == "deny" and r["rule_id"] == "GG6"
                                                        for r in crm_audit),
        "some_leads": bool(result.leads),
        "clean": not clean.stale and clean_copy
        and not any(lead.owner_source != "crm" for lead in clean.leads),
    }  # fmt: skip
    yes = {k: "yes" if v else "NO" for k, v in ok.items()}
    rr = sum(lead.owner_source == "round_robin" for lead in result.leads)
    misses = c["not_enriched"] + c["bad_enrichment"]
    say(f"outbound: {c['signals']} signals, {c['stale']} stale dropped, exactly the planted ones: {yes['stale_exact']}")
    say(f"outbound: {c['suppressed']} suppressed, {misses} of {result.lookups} "
        f"lookups found nothing ({null_rate.observed:.1%}, max 10%): {yes['enrichment']}")
    say(f"outbound: {c['below_threshold']} scored under 60, {len(result.leads)} leads, {rr} routed by round robin "
        f"(no CRM owner), every lead has an owner: {yes['owned']}")
    say(f"outbound: every sequence passes the copy checks: {yes['copy']}")
    say(f"outbound: CRM sync without a person's yes: {synced.written} written, {synced.refused} refused and "
        f"audited: {yes['crm']}")
    say("outbound: plan written to outbound_plan.json (nothing applied)")
    say(f"outbound: clean data has no stale signals or round-robin leads, and its copy passes: {yes['clean']}")
    if not ok["some_leads"]:
        say("outbound: no leads at all: NO")
    return all(ok.values())


def main(argv: Sequence[str] | None = None, say: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--only", choices=("audit", "engine", "guard", "eval", "dedupe", "outbound"))
    ap.add_argument("--accounts", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=sample_data.SEED, help="seed for the audit step's sample data")
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    steps: dict[str, Callable[[], bool]] = {
        "audit": lambda: step_audit(args.out, args.accounts, say, args.seed),
        "engine": lambda: step_engine(args.out, say),
        "guard": lambda: step_guard(say),
        "eval": lambda: step_eval(say),
        "dedupe": lambda: step_dedupe(args.out, args.accounts, say),
        "outbound": lambda: step_outbound(args.out, args.accounts, say),
    }
    chosen = [args.only] if args.only else list(steps)
    needs_db = {"engine", "dedupe", "outbound"} & set(chosen)
    built = (args.out / "warehouse.db").exists() and (args.out / "csv" / "answer_key.json").exists()
    if needs_db and "audit" not in chosen and not built:
        chosen.insert(0, "audit")
    failed = [name for name in chosen if not steps[name]()]
    say("demo: all steps gave the expected answer" if not failed else f"demo: FAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
