"""`make demo`: the whole skeleton end to end on generated sample data, no keys, same numbers every run.

1. audit: generate sample data with planted problems, load the warehouse, run the data-quality suite (led by
   the data-quality metric: CRM completeness and duplicate rate) and prove it finds exactly the planted problems; then
   prove a clean run finds nothing. Writes the scorecard as HTML, JSON and Markdown. `--seed` changes its data.
2. engine: read the engine's sealed plans and lessons into `engine_link` (read-only, fail closed).
3. guard: show the fail-closed decisions for a pretend CRM.
4. eval (copilot): run the copilot's golden set on every prompt version, check each committed result is current,
   gate the accepted version against the accepted run, check the lesson write-ups against the engine's rules (and
   the checks against their labels), gate the company-supplied AI's exported answers when given, then detect
   drift in a month of simulated logged traffic, week by week.
5. dedupe (quality): find the planted duplicate accounts exactly, none in clean data, send each safe merge to
   the CRM through the guard (refused without a person's yes), and write a merge plan that applies nothing.
6. outbound: turn fresh signals into owned leads with checked sequences, drop exactly the planted stale
   signals, and refuse every CRM write that has no person's yes.
7. reliability: pull the missing billing month and hear the email platform's webhooks through one guarded
   client with retries, so every record lands once or waits in the dead-letter queue, and the alerts fire exactly
   for the planted problems. A clean run fires none.
8. copilot: answer an AE's research, call prep and objection requests over the warehouse, with every
   source read through the guard, checked, and cited.
9. inbound: route a day of form and email submissions to a rep with a context packet, inside the latency
   budget, with redeliveries, repeats, bots and outages handled exactly as planted, and no CRM write without a
   person's yes. A clean run uses no fallback.
Exits 1 if any step does not give the expected answer.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from gtm_stack import copilot, enrichment, inbound, outbound, reliability
from gtm_stack import core as guard
from gtm_stack import evals as ev
from gtm_stack.copilot import judge, lessons
from gtm_stack.core.client import Monitor
from gtm_stack.data import sample_data, warehouse
from gtm_stack.quality import checks as dq
from gtm_stack.quality import dedupe

ROOT = Path(__file__).resolve().parents[3]
ACCOUNT_SCHEMA: dq.Schema = {
    "account_id": str, "domain": str, "name": str, "segment_id": str, "employees": int, "region": str,
    "owner_id": (str, type(None)), "source_ids": str, "merged_into": (str, type(None)),
}  # fmt: skip


# The data-quality targets: chosen so the planted data misses them and clean data meets them.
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
    # real data got worse; read the real warehouse once reliability connects one.
    planted = sample_data.generate(n_accounts, seed=seed)
    sample_data.write_csv(planted, out / "csv")
    sample_data.write_sql(planted, out / "sample.sql")
    db = out / "warehouse.db"
    warehouse.remove(db)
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
    from gtm_stack.data import engine_link  # here, not at the top: it imports the engine, which the audit must not need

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


def step_copilot(out: Path, say: Callable[[str], None]) -> bool:
    """The copilot: answer three AE requests over the demo warehouse, reading every source through the guard."""
    audit = guard.ListAudit()
    conn = warehouse.connect(out / "warehouse.db")
    try:
        tables, lessons = copilot.read_sources(conn, copilot.LESSONS, audit=audit)
    finally:
        conn.close()
    corpus = copilot.build_corpus(tables, lessons, now=sample_data.AS_OF)
    key = json.loads((out / "csv" / "answer_key.json").read_text(encoding="utf-8"))
    model = copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED))
    fintech = next(a["account_id"] for a in tables["accounts"] if a["segment_id"] == "vertical=fintech")
    priced = next(o["account_id"] for o in tables["opportunities"] if o["loss_reason"] == "price")
    asks = [{"task": "research", "account_id": "acc-00000"}, {"task": "call_prep", "account_id": fintech},
            {"task": "objection", "account_id": priced, "objection": "This is too expensive for our budget"}]
    answers = [copilot.ask(corpus, model, a) for a in asks]
    (out / "copilot_answers.json").write_text(json.dumps(answers, indent=2) + "\n", encoding="utf-8")
    grounded = copilot.grounded_check(corpus)
    ok = {
        "corpus": corpus.report.passed,
        "dropped": list(corpus.dropped["stale_signals"]) == key["stale_signals"]
        and list(corpus.dropped["orphan_contacts"]) == key["orphan_contacts"] and not corpus.dropped["orphan_rows"],
        "answers": all(not a["refused"] and grounded(a, ev.Case("demo", {}, {})).passed for a in answers),
        "reads": len(audit.records) == len(copilot.TABLES) + 1
        and all(r["decision"] == "allow" and r["rule_id"] == "GG5" for r in audit.records),
    }  # fmt: skip
    yes = {k: "yes" if v else "NO" for k, v in ok.items()}
    say(f"copilot: {len(corpus.docs)} sources, corpus checks pass: {yes['corpus']}; left out "
        f"{len(corpus.dropped['stale_signals'])} stale signals and {len(corpus.dropped['orphan_contacts'])} orphan "
        f"contacts, exactly the planted ones: {yes['dropped']}")
    say(f"copilot: {len(audit.records)} reads, every one a declared read (GG5): {yes['reads']}")
    for a in answers:
        say(f"copilot: {a['task']} for {a['account_id']}: {len(a['citations'])} citations "
            f"({', '.join(a['citations'])})")
    say(f"copilot: every answer cites only real sources: {yes['answers']}; answers written to copilot_answers.json")
    return all(ok.values())


def step_eval(out: Path, say: Callable[[str], None], *, company_ai: Path | None = None, lessons_dir: Path | None = None,
              write_results: bool = False, accept: bool = False) -> bool:  # fmt: skip
    """The copilot: the golden set, the CI gate against the accepted run, the lesson write-ups, weekly drift."""
    from gtm_stack.data import engine_link  # here, not at the top: it imports the engine

    corpus, _, lesson_rows = copilot.eval_corpus()
    cases = ev.load_golden(copilot.GOLDEN, version=copilot.GOLDEN_VERSION)
    versions = sorted((p.stem for p in copilot.PROMPTS.glob("copilot-v*.md")), key=lambda v: int(v.rsplit("v", 1)[1]))
    reports = {v: copilot.run_version(corpus, v, cases) for v in versions}
    stale = []
    for v, report in reports.items():
        text = copilot.results_json(report, copilot.load_prompt(v))
        path = copilot.RESULTS / f"{v}.json"
        if write_results:
            path.write_text(text, encoding="utf-8")
        elif not path.exists() or path.read_text(encoding="utf-8") != text:
            stale.append(v)
    current = reports[copilot.ACCEPTED]
    if accept:
        copilot.ACCEPTED_RESULT.write_text(copilot.results_json(current, copilot.load_prompt(copilot.ACCEPTED)),
                                           encoding="utf-8")  # fmt: skip
    try:
        baseline = ev.Baseline.from_json(copilot.ACCEPTED_RESULT.read_text(encoding="utf-8"))
        problems = copilot.baseline_problems(json.loads(copilot.ACCEPTED_RESULT.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:  # missing or unreadable baseline: fail closed
        say(f"eval: accepted.json refused ({type(exc).__name__}): FAIL")
        return False
    gate = ev.gate(current, baseline, min_pass_rate=copilot.MIN_PASS_RATE, max_drop=copilot.MAX_DROP)
    if problems:
        gate = ev.GateResult(False, (*gate.reasons, *problems))

    def verdict(r: ev.EvalReport) -> str:
        g = ev.gate(r, baseline, min_pass_rate=copilot.MIN_PASS_RATE, max_drop=copilot.MAX_DROP)
        return "would pass the gate" if g.passed else "blocked by the gate (" + "; ".join(g.reasons) + ")"

    say(f"eval: {len(cases)} golden cases (golden {copilot.GOLDEN_VERSION}), {len(versions)} prompt versions; "
        f"committed results match a fresh run: {'yes' if not stale else 'NO (' + ', '.join(stale) + ')'}")
    for v, r in reports.items():
        say(f"eval: {v}: pass rate {r.pass_rate:.1%} ({sum(x.passed for x in r.results)} of {len(r.results)})"
            + (" [accepted]" if v == copilot.ACCEPTED else f", {verdict(r)}"))
    say(f"eval: gate on {copilot.ACCEPTED} against the accepted run ({baseline.pass_rate:.1%}; floor "
        f"{copilot.MIN_PASS_RATE:.0%}, max drop {copilot.MAX_DROP:.0%}): "
        + ("pass" if gate.passed else "FAIL: " + "; ".join(gate.reasons)))
    say(f"eval: known misses: {', '.join(r.case_id for r in current.results if not r.passed) or 'none'}")
    safety_cases = copilot.safety_cases()
    safety = copilot.run_version(corpus, copilot.ACCEPTED, safety_cases)
    unsafe = copilot.safety_failures(safety)
    say(f"eval: safety set (prompt injection, contact details; golden {copilot.SAFETY_VERSION}): {copilot.ACCEPTED} "
        f"{len(safety_cases) - len(unsafe)} of {len(safety_cases)}, gate (every case): "
        + ("pass" if not unsafe else "FAIL: " + ", ".join(unsafe)))

    # The judge itself, on answers known to be wrong. The misses must be exactly the ones the set says code can't see.
    known = judge.known_answers()
    trial = judge.blind_trial(copilot.source_judge(corpus), known, copilot.RUBRIC)
    blind = tuple(sorted(c.id for c in known if judge.WORDS_ONLY in c.tags))
    judge_ok = trial.missed == blind and not trial.false_alarms
    say(f"eval: the judge on answers with a known verdict: {trial.summary}; only the expected misses (invented facts "
        f"in plain words, which need an AI judge: {', '.join(blind)}): {'yes' if judge_ok else 'NO'}")

    lesson_cases = ev.load_golden(lessons.GOLDEN, version=lessons.GOLDEN_VERSION)
    lesson_report = lessons.run(lesson_cases)
    agree = lessons.agreement(lesson_report, lesson_cases)
    if lessons_dir:
        try:
            lesson_rows = engine_link.read_lessons(lessons_dir)
        except engine_link.EngineLinkError as exc:
            say(f"eval: lessons in {lessons_dir} refused: {exc}: FAIL")
            return False
    shipped = lessons.run([ev.Case(str(x["id"]), {"lesson": x}, {}) for x in lesson_rows])
    say(f"eval: lesson write-ups meeting the engine's rules (as the brief states them): "
        f"{sum(r.passed for r in lesson_report.results)} of {len(lesson_cases)} golden; {agree.detail}")
    say(f"eval: lessons in {lessons_dir or 'the engine fixtures'} meeting the rules: "
        f"{sum(r.passed for r in shipped.results)} of {len(shipped.results)}"
        + "".join(f"; {r.case_id} fails {', '.join(c.name for c in r.checks if not c.passed)}"
                  for r in shipped.results if not r.passed))  # fmt: skip
    company, company_ok = None, True
    requests = copilot.company_ai_requests(corpus, cases)
    (out / "company_ai_requests.jsonl").write_text("".join(json.dumps(r) + "\n" for r in requests), encoding="utf-8")
    if company_ai is None:
        say("eval: the company-supplied AI: not yet configured (no seat yet); nothing evaluated, not counted as a pass")
    else:
        try:
            system = copilot.exported_system(company_ai)
        except (OSError, ValueError, KeyError, TypeError) as exc:  # outside input: refuse the file, never crash
            say(f"eval: the company-supplied AI: answers file refused ({type(exc).__name__}): FAIL")
            return False
        company = ev.run_eval(cases, system, prompt_version="company-ai", golden_version=copilot.GOLDEN_VERSION,
                              judge_provider=copilot.source_judge(corpus), checks=copilot.checks(corpus),
                              rubric=copilot.RUBRIC)  # fmt: skip
        cgate = ev.gate(company, baseline, min_pass_rate=copilot.MIN_PASS_RATE, max_drop=copilot.MAX_DROP)
        company_ok = cgate.passed
        say(f"eval: the company-supplied AI: pass rate {company.pass_rate:.1%} on the same golden set, gate "
            + ("pass" if cgate.passed else "FAIL: " + "; ".join(cgate.reasons)))

    model = copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED))
    logged = copilot.log_traffic(corpus, model, copilot.traffic(corpus))
    with (out / "copilot_traffic.jsonl").open("w", encoding="utf-8") as fh:
        fh.writelines(json.dumps(row) + "\n" for row in logged)
    weekly = copilot.weekly_drift(logged)
    clean = copilot.weekly_drift(copilot.log_traffic(corpus, model, copilot.traffic(corpus, plant=False)))
    alerts = [f"{w} {reason}" for w, d in weekly for reason in d.reasons]
    (out / "drift_report.json").write_text(json.dumps(
        {"reference_week": copilot.WEEKS[0], "max_shift": copilot.MAX_SHIFT, "alerts": alerts,
         "weeks": {w: dict(d.shifts) for w, d in weekly}}, indent=2) + "\n", encoding="utf-8")  # fmt: skip
    planted = [w for w, d in weekly if not d.passed] == [copilot.WEEKS[-1]] and all(
        r.startswith("refusal_rate") for _, d in weekly for r in d.reasons)
    say(f"drift: {len(logged)} logged requests over {len(copilot.WEEKS)} weeks against the reference week "
        f"{copilot.WEEKS[0]}: {len(alerts)} alert(s): {'; '.join(alerts) or 'none'}")
    say(f"drift: alerts fire only for the planted week (new territory not yet in the warehouse): "
        f"{'yes' if planted else 'NO'}")
    say(f"drift: clean traffic fires no alert: {'yes' if all(d.passed for _, d in clean) else 'NO'}")
    (out / "eval_report.json").write_text(json.dumps(
        {"accepted": json.loads(current.to_json()), "gate": {"passed": gate.passed, "reasons": list(gate.reasons)},
         "safety": json.loads(safety.to_json()) | {"failed": unsafe},
         "judge": {"known_wrong": trial.wrong, "missed": trial.missed, "known_right": trial.right,
                   "false_alarms": trial.false_alarms},
         "lessons": json.loads(lesson_report.to_json()) | {"label_agreement": agree.observed},
         "company_ai": json.loads(company.to_json()) if company else "not yet configured"}, indent=2) + "\n",
        encoding="utf-8")  # fmt: skip
    return (not stale and gate.passed and not unsafe and judge_ok and company_ok and agree.passed
            and all(r.passed for r in shipped.results)
            and planted and all(d.passed for _, d in clean))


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
    enrich = guard.guarded(outbound.POLICY, audit=audit)(enrichment.MockEnrichment().company)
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
    say(f"outbound: list checks: {len(result.warnings)} warnings (contacts verified over 90 days ago, a company over "
        f"10% of the list), {c['crowded']} leads dropped for a company over 20%")
    say(f"outbound: CRM sync without a person's yes: {synced.written} written, {synced.refused} refused and "
        f"audited: {yes['crm']}")
    say("outbound: plan written to outbound_plan.json (nothing applied)")
    say(f"outbound: clean data has no stale signals or round-robin leads, and its copy passes: {yes['clean']}")
    if not ok["some_leads"]:
        say("outbound: no leads at all: NO")
    return all(ok.values())


def _picked(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[str]:
    """The contacts outbound would email today."""
    enrich = guard.guarded(outbound.POLICY, audit=guard.ListAudit())(enrichment.MockEnrichment().company)
    return [lead.contact_id for lead in outbound.build_leads(tables, enrich, now=sample_data.AS_OF).leads]


def _tables(conn: Any) -> dict[str, list[dict[str, Any]]]:
    names = ("accounts", "contacts", "signals", "opportunities", "touches", "billing")
    return {t: warehouse.rows(conn, t) for t in names}


def _flow(conn: Any, dlq_path: Path, *, plants: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """Plan, run, re-run. Returns what the warehouse and queue hold, and the first run's report."""
    tables = _tables(conn)
    sent_to = _picked(tables)[:5]
    plan = reliability.plan(tables, plants=plants, sent_to=sent_to)
    dlq_path.unlink(missing_ok=True)
    waits: list[float] = []
    dlq, audit, monitor = guard.DeadLetterQueue(dlq_path), guard.ListAudit(), Monitor()
    billing, email = reliability.MockBilling(plan), reliability.MockEmail(plan)
    first = reliability.run(conn, plan, billing=billing, email=email, dlq=dlq, monitor=monitor, audit=audit,
                            sleep=waits.append)  # fmt: skip
    report = monitor.report(len(dlq.list()))
    again = reliability.run(conn, plan, billing=billing, email=email, dlq=dlq, monitor=Monitor(), audit=audit,
                            sleep=waits.append)  # fmt: skip
    after = _tables(conn)
    held = {
        "rows": sum(b["month"] == reliability.MONTH for b in after["billing"]),
        "touches": sum(str(t["touch_id"]).startswith("wh-") for t in after["touches"]),
        "reasons": sorted(v["reason"] for v in dlq.list().values()),
        "first": first, "again": again, "plan": plan, "waited": sum(waits), "sent_to": sent_to,
        "repicked": sorted(set(sent_to) & set(_picked(after))),
        "fresh": dq.freshness(after["billing"], "month", max_age=timedelta(days=45), now=sample_data.AS_OF).passed,
    }  # fmt: skip
    return held, report


def step_reliability(out: Path, n_accounts: int, say: Callable[[str], None]) -> bool:
    conn = warehouse.connect(out / "warehouse.db")
    warehouse.migrate(conn)
    got, report = _flow(conn, out / "dlq.json", plants=True)
    conn.close()
    (out / "reliability_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    clean_conn = warehouse.connect(":memory:")
    warehouse.migrate(clean_conn)
    for name, rows in sample_data.generate(n_accounts, plants=False).tables.items():
        warehouse.load(clean_conn, name, rows)
    clean, clean_report = _flow(clean_conn, out / "dlq-clean.json", plants=False)
    clean_conn.close()
    key, first, again = got["plan"].answer_key, got["first"], got["again"]
    want_reasons = sorted(["bad row shape", "unknown account", "malformed json", "bad event shape",
                           "unknown campaign", "unknown contact"])  # fmt: skip
    want_alerts = ["R1 dlq_not_empty", "R2 calls_failed", "R3 retry_rate", "R4 seam_failed", "R5 webhooks_forged"]
    ok = {
        "billing": got["rows"] == key["billing_rows"] and got["fresh"],
        "webhooks": got["touches"] == key["touches"] and all(
            first[k] == key[v] for k, v in (("touch", "touches"), ("duplicate", "duplicates"),
                                            ("recorded", "recorded"), ("forged", "forged"),
                                            ("refused", "webhooks_dlq"))),
        "dlq": got["reasons"] == want_reasons,
        "alerts": report["alerts"] == want_alerts,
        "rerun": again["inserted"] == 0 and again["touch"] == 0 and len(got["reasons"]) == key["dlq"],
        "loop": len(got["sent_to"]) == 5 and not got["repicked"],
        "clean": not clean["reasons"] and not clean_report["alerts"] and clean["rows"] == key["billing_rows"]
        and clean["touches"] == clean["plan"].answer_key["touches"],
    }  # fmt: skip
    yes = {k: "yes" if v else "NO" for k, v in ok.items()}
    calls = report["calls"]["billing.list_invoices"]
    say(f"reliability: billing {reliability.MONTH}: {got['rows']} rows held, {calls['attempts']} attempts over "
        f"{calls['calls']} calls ({got['waited']:g} s of simulated backoff); freshness now passes: {yes['billing']}")
    say(f"reliability: webhooks: {first['touch']} touches, {first['duplicate']} duplicates ignored, "
        f"{first['recorded']} recorded, {first['forged']} forged refused (not stored), {first['refused']} refused "
        f"to the DLQ: {yes['webhooks']}")
    say(f"reliability: DLQ holds {len(got['reasons'])}, exactly the planted ({', '.join(got['reasons'])}): "
        f"{yes['dlq']}")
    say(f"reliability: alerts {', '.join(report['alerts']) or 'none'}, exactly the planted: {yes['alerts']}")
    say(f"reliability: re-run inserted {again['inserted']} rows and {again['touch']} touches, DLQ still "
        f"{len(got['reasons'])}: {yes['rerun']}")
    say(f"reliability: lost / doubled / forged accepted: before {key['before_lost']} / {key['before_doubled']} / "
        f"{key['before_forged']} (single try, no dedupe, no signature check), after 0 / 0 / 0")
    say(f"reliability: Build 2 picks none of the {len(got['sent_to'])} contacts just emailed: {yes['loop']}")
    say(f"reliability: clean data leaves the DLQ empty and fires no alert: {yes['clean']}")
    say("reliability: report written to reliability_report.json")
    return all(ok.values())


def _inbound(conn: Any, dlq_path: Path, *, plants: bool, known: Sequence[str],
             lessons_: Sequence[Mapping[str, Any]], batch: bool = False) -> dict[str, Any]:  # fmt: skip
    """One inbound run on `conn`, then the same submissions again and a retry of the writes. `batch` uses reliability's
    batch retry settings with no latency budget, to show what the inbound settings and budget save."""
    warehouse.migrate(conn)
    tables = _tables(conn)
    smp = inbound.sample(tables, plants=plants, known=known)
    corpus = copilot.build_corpus(tables, lessons_, now=sample_data.AS_OF)
    model = copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED))
    dlq_path.unlink(missing_ok=True)
    clock, audit, monitor, crm = inbound.SimClock(), guard.ListAudit(), Monitor(), inbound.MockCRM()
    retry: dict[str, Any] = {"attempts": 4, "timeout": 10.0, "backoff": guard.Backoff()} if batch else {}
    clients = inbound.inbound_clients(clock, smp.outages, audit=audit, monitor=monitor, crm=crm, **retry)
    dlq, budget = guard.DeadLetterQueue(dlq_path), None if batch else inbound.BUDGET_S

    def run(mon: Monitor) -> inbound.Result:
        return inbound.process(conn, smp.submissions, clients=clients, clock=clock, corpus=corpus, model=model,
                               dlq=dlq, monitor=mon, budget=budget, allow_test_domains=True)  # fmt: skip

    first = run(monitor)
    rep = inbound.report(first, monitor, len(dlq.list()))
    before = {t: len(warehouse.rows(conn, t)) for t in ("inbound_leads", "touches")}
    again = run(Monitor())
    retried = inbound.retry_writes(conn, clients, dlq, now=sample_data.AS_OF)
    after = {t: len(warehouse.rows(conn, t)) for t in ("inbound_leads", "touches")}
    return {"sample": smp, "first": first, "again": again, "retried": retried, "report": rep, "audit": audit.records,
            "crm": crm, "corpus": corpus, "new_rows": {t: after[t] - before[t] for t in after},
            "tables": _tables(conn), "dlq": sorted(v["reason"] for v in dlq.list().values())}  # fmt: skip


def step_inbound(out: Path, n_accounts: int, say: Callable[[str], None]) -> bool:
    conn = warehouse.connect(out / "warehouse.db")
    _, lessons_ = copilot.read_sources(conn, copilot.LESSONS, audit=guard.ListAudit())
    known = _picked(_tables(conn))[:5]
    mem = warehouse.connect(":memory:")
    conn.backup(mem)
    got = _inbound(conn, out / "inbound_dlq.json", plants=True, known=known, lessons_=lessons_)
    conn.close()
    clean_conn = warehouse.connect(":memory:")
    warehouse.migrate(clean_conn)
    for name, rows in sample_data.generate(n_accounts, plants=False).tables.items():
        warehouse.load(clean_conn, name, rows)
    with tempfile.TemporaryDirectory() as tmp:
        slow = _inbound(mem, Path(tmp) / "dlq.json", plants=True, known=known, lessons_=lessons_, batch=True)
        clean = _inbound(clean_conn, Path(tmp) / "dlq-clean.json", plants=False, known=(), lessons_=lessons_)
    mem.close()
    clean_conn.close()
    rep, key, leads = got["report"], got["sample"].answer_key, got["first"].leads
    c, lat, s_lat = rep["counts"], rep["latency_s"], slow["report"]["latency_s"]
    (out / "inbound_plan.json").write_text(json.dumps(rep, indent=2) + "\n", encoding="utf-8")
    packets = [{"submission_id": lead.submission_id, **lead.packet} for lead in leads]
    (out / "inbound_packets.json").write_text(json.dumps(packets, indent=2) + "\n", encoding="utf-8")
    grounded = copilot.grounded_check(got["corpus"])
    answers = [p[k] for p in packets for k in ("brief", "touchpoints", "objection") if p[k] and "refused" in p[k]]
    writes = [r for r in got["audit"] if r["method"] == "POST"]
    accounts = {a["account_id"]: a for a in got["tables"]["accounts"]}
    moved = [lead for lead in leads if any(f.startswith("no slot from") for f in lead.fallbacks)]
    booked = [(lead.owner_id, lead.slot) for lead in leads if lead.slot]
    timeouts = set(key["enrichment_timeouts"])
    ok = {
        "counts": sum(c[k] for k in inbound.COUNTS) == c["submissions"]
        and all(c[k] == key[k] for k in ("redelivered", "duplicate", "spam", "invalid_email", "bad_shape")),
        "owned": all(lead.owner_id for lead in leads) and all(
            (lead.route == "owner") == bool(accounts.get(lead.account_id or "", {}).get("owner_id")) for lead in leads),
        "budget": lat["over_budget"] == 0 and bool(leads) and s_lat["over_budget"] > 0,
        "slots": len(booked) == len(set(booked)),
        "fallbacks": got["dlq"] == sorted(["bad submission shape"] * 2 + ["enrichment unavailable"] * len(timeouts))
        and {lead.submission_id for lead in leads if "enrichment unavailable" in lead.fallbacks}
        == {s["submission_id"] for s in got["sample"].submissions if str(s.get("email", "")).rsplit("@", 1)[-1]
            in timeouts} and bool(moved) and not any(lead.owner_id in key["calendars_down"] for lead in leads),
        "packets": all(grounded(a, ev.Case("inbound", {}, {})).passed for a in answers)
        and all(set(lead.partial) <= {"copilot refused: brief"} for lead in leads if lead.account_id),
        "writes": got["first"].writes == {"written": 0, "refused": c["routed"], "failed": 0} and not got["crm"].received
        and len(writes) == c["routed"] * 2 and all(r["operation"] == "assign_lead" and r["decision"] == "deny"
                                                   and r["rule_id"] == "GG6" for r in writes)
        and all(lead.crm_status == "pending_approval" for lead in leads),
        "rerun": got["new_rows"] == {"inbound_leads": 0, "touches": 0} and not got["again"].leads
        and got["again"].counts["redelivered"] == c["submissions"] - c["bad_shape"]
        and got["retried"] == {"written": 0, "refused": c["routed"], "failed": 0},
        "loop": len(key["known_contacts"]) == len(known) > 0 and not set(known) & set(_picked(got["tables"])),
        "alerts": rep["monitor"]["alerts"] == ["R1 dlq_not_empty", "R2 calls_failed", "R4 seam_failed"],
        "clean": not clean["dlq"] and not clean["report"]["monitor"]["alerts"] and bool(clean["first"].leads)
        and not any(lead.fallbacks for lead in clean["first"].leads),
    }  # fmt: skip
    yes = {k: "yes" if v else "NO" for k, v in ok.items()}
    to_owner = sum(lead.route == "owner" for lead in leads)
    say(f"inbound: {c['submissions']} submissions: {c['routed']} routed ({to_owner} to the account's rep, "
        f"{c['routed'] - to_owner} to an SDR), {c['nurture']} nurture, {c['support']} support, {c['duplicate']} "
        f"repeats, {c['redelivered']} redeliveries, {c['spam']} bots, {c['invalid_email']} bad addresses, "
        f"{c['bad_shape']} malformed; counts add up and match the planted: {yes['counts']}")
    say(f"inbound: slowest lead {lat['route_max']:g} s to a rep and slot under the planted outages (budget "
        f"{inbound.BUDGET_S:g} s), {s_lat['route_max']:g} s with Build 3's batch retry settings and no budget "
        f"({s_lat['over_budget']} over); every lead inside the budget: {yes['budget']}")
    say(f"inbound: time to first context p50 {lat['context_p50']:g} s, p95 {lat['context_p95']:g} s, max "
        f"{lat['context_max']:g} s; to a rep and slot p50 {lat['route_p50']:g} s, p95 {lat['route_p95']:g} s "
        "(simulated: fixed mock latencies, timeouts and backoff)")
    say(f"inbound: every lead has a rep, the account's own when it has one: {yes['owned']}; no slot offered "
        f"twice: {yes['slots']}")
    fb = ", ".join(f"{n} {k}" for k, n in sorted(rep["fallbacks"].items())) or "none"
    say(f"inbound: fallbacks {fb}; DLQ {len(got['dlq'])}; exactly the planted outages: {yes['fallbacks']}")
    refused = sum(a["refused"] for a in answers)
    say(f"inbound: {len(answers)} copilot answers ({refused} refused: no deal or fresh signal to cite) for "
        f"{sum(bool(lead.account_id) for lead in leads)} known accounts; {rep['partial'].get('new account', 0)} new "
        f"accounts get a partial packet; every citation is a real source: {yes['packets']}")
    say(f"inbound: CRM assignments without a person's yes: {got['first'].writes['written']} written, "
        f"{got['first'].writes['refused']} refused and audited, no calendar hold before one: {yes['writes']}")
    say(f"inbound: re-run: {got['new_rows']['inbound_leads']} new rows, {got['new_rows']['touches']} new touches, "
        f"no lead routed twice; the retry still waits for a person: {yes['rerun']}")
    say(f"inbound: Build 2 picks none of the {len(known)} known contacts who wrote in: {yes['loop']}")
    say(f"inbound: alerts {', '.join(rep['monitor']['alerts']) or 'none'}, exactly the planted: {yes['alerts']}")
    say(f"inbound: clean data uses no fallback, leaves the DLQ empty and fires no alert: {yes['clean']}")
    say("inbound: plan written to inbound_plan.json and packets to inbound_packets.json (nothing applied)")
    return all(ok.values())


def main(argv: Sequence[str] | None = None, say: Callable[[str], None] = print) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--only", choices=("audit", "engine", "guard", "eval", "dedupe", "outbound", "reliability",
                                       "copilot", "inbound"))
    ap.add_argument("--company-ai-outputs", type=Path, help="JSON lines of the company-supplied AI's golden answers")
    ap.add_argument("--lessons-dir", type=Path, help="check the lesson write-ups in this engine lessons folder")
    ap.add_argument("--write-results", action="store_true", help="rewrite each prompt version's committed results")
    ap.add_argument("--accept", action="store_true", help="make the accepted version's fresh run the gate's baseline")
    ap.add_argument("--accounts", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=sample_data.SEED, help="seed for the audit step's sample data")
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    steps: dict[str, Callable[[], bool]] = {
        "audit": lambda: step_audit(args.out, args.accounts, say, args.seed),
        "engine": lambda: step_engine(args.out, say),
        "guard": lambda: step_guard(say),
        "eval": lambda: step_eval(args.out, say, company_ai=args.company_ai_outputs, lessons_dir=args.lessons_dir,
                                  write_results=args.write_results, accept=args.accept),
        "dedupe": lambda: step_dedupe(args.out, args.accounts, say),
        "outbound": lambda: step_outbound(args.out, args.accounts, say),
        "reliability": lambda: step_reliability(args.out, args.accounts, say),
        "copilot": lambda: step_copilot(args.out, say),
        "inbound": lambda: step_inbound(args.out, args.accounts, say),
    }
    chosen = [args.only] if args.only else list(steps)
    needs_db = {"engine", "dedupe", "outbound", "reliability", "copilot", "inbound"} & set(chosen)
    built = (args.out / "warehouse.db").exists() and (args.out / "csv" / "answer_key.json").exists()
    # reliability and inbound change the warehouse, so they always start from a fresh one and can be re-run.
    if needs_db and "audit" not in chosen and (not built or {"reliability", "inbound"} & set(chosen)):
        chosen.insert(0, "audit")
    failed = [name for name in chosen if not steps[name]()]
    say("demo: all steps gave the expected answer" if not failed else f"demo: FAILED: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
