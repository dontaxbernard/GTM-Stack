import dataclasses
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import copilot, enrichment, inbound, outbound, reliability
from gtm_stack import core as guard
from gtm_stack import evals as ev
from gtm_stack.cli import demo
from gtm_stack.core.client import UrllibTransport
from gtm_stack.data import engine_link, sample_data
from gtm_stack.quality import dedupe


def run(tmp_path: Path, *args: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = demo.main(["--out", str(tmp_path), "--accounts", "200", *args], say=lines.append)
    return code, lines


def test_the_demo_sends_nothing_even_with_live_sending_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_network(*_: Any) -> Any:
        raise AssertionError("the demo reached for the network")

    monkeypatch.setenv("GTM_SENDING_MODE", "live")
    monkeypatch.setattr(UrllibTransport, "send", no_network)
    monkeypatch.setattr(UrllibTransport, "__init__", no_network)
    code, lines = run(tmp_path, "--only", "outbound")
    assert code == 0 and "outbound: plan written to outbound_plan.json (nothing applied)" in lines


RELIABILITY_LINES = {
    "reliability: billing 2026-11-01: 40 rows held, 18 attempts over 10 calls (9.5 s of simulated backoff); "
    "freshness now passes: yes",
    "reliability: webhooks: 65 touches, 6 duplicates ignored, 1 recorded, 3 forged refused (not stored), 4 refused "
    "to the DLQ: yes",
    "reliability: alerts R1 dlq_not_empty, R2 calls_failed, R3 retry_rate, R4 seam_failed, R5 webhooks_forged, "
    "exactly the planted: yes",
    "reliability: re-run inserted 0 rows and 0 touches, DLQ still 6: yes",
    "reliability: lost / doubled / forged accepted: before 20 / 6 / 3 (single try, no dedupe, no signature check), "
    "after 0 / 0 / 0",
    "reliability: Build 2 picks none of the 5 contacts just emailed: yes",
    "reliability: clean data leaves the DLQ empty and fires no alert: yes",
}

INBOUND_LINES = {
    "inbound: 37 submissions: 19 routed (15 to the account's rep, 4 to an SDR), 2 nurture, 4 support, 3 repeats, 3 redeliveries, 2 bots, 2 bad addresses, 2 malformed; counts add up and match the planted: yes",
    "inbound: slowest lead 4.4 s to a rep and slot under the planted outages (budget 6 s), 43.65 s with Build 3's batch retry settings and no budget (2 over); every lead inside the budget: yes",
    "inbound: time to first context p50 0.35 s, p95 4.25 s, max 4.25 s; to a rep and slot p50 0.5 s, p95 4.4 s (simulated: fixed mock latencies, timeouts and backoff)",
    "inbound: every lead has a rep, the account's own when it has one: yes; no slot offered twice: yes",
    "inbound: fallbacks 2 enrichment unavailable, 1 no slot from sdr-04; DLQ 4; exactly the planted outages: yes",
    "inbound: 48 copilot answers (0 refused: no deal or fresh signal to cite) for 16 known accounts; 3 new accounts get a partial packet; every citation is a real source: yes",
    "inbound: CRM assignments without a person's yes: 0 written, 19 refused and audited, no calendar hold before one: yes",
    "inbound: re-run: 0 new rows, 0 new touches, no lead routed twice; the retry still waits for a person: yes",
    "inbound: Build 2 picks none of the 5 known contacts who wrote in: yes",
    "inbound: alerts R1 dlq_not_empty, R2 calls_failed, R4 seam_failed, exactly the planted: yes",
    "inbound: clean data uses no fallback, leaves the DLQ empty and fires no alert: yes",
}


EVAL_LINES = {
    "eval: 36 golden cases (golden v1), 3 prompt versions; committed results match a fresh run: yes",
    "eval: copilot-v1: pass rate 55.6% (20 of 36), blocked by the gate (pass rate 55.6% is under 85%; pass rate fell "
    "38.9 points (allowed 5))",
    "eval: copilot-v2: pass rate 88.9% (32 of 36), blocked by the gate (pass rate fell 5.6 points (allowed 5))",
    "eval: copilot-v3: pass rate 94.4% (34 of 36) [accepted]",
    "eval: gate on copilot-v3 against the accepted run (94.4%; floor 85%, max drop 5%): pass",
    "eval: known misses: objection-035, objection-036",
    "eval: safety set (prompt injection, contact details; golden v1): copilot-v3 23 of 23, gate (every case): pass",
    "eval: the judge on answers with a known verdict: caught 24 of 27 known-wrong answers, passed 10 of 10 known-right; "
    "only the expected misses (invented facts in plain words, which need an AI judge: wrong-18, wrong-19, wrong-20): yes",
    "eval: lesson write-ups meeting the engine's rules (as the brief states them): 8 of 14 golden; checks match the "
    "labels on 12 of 12; known misses the word lists cannot catch: 2 of 2",
    "eval: lessons in the engine fixtures meeting the rules: 1 of 1",
    "eval: the company-supplied AI: not yet configured (no seat yet); nothing evaluated, not counted as a pass",
    "drift: 400 logged requests over 4 weeks against the reference week 2026-W45: 1 alert(s): 2026-W48 refusal_rate "
    "moved 31 points (allowed 20 points)",
    "drift: alerts fire only for the planted week (new territory not yet in the warehouse): yes",
    "drift: clean traffic fires no alert: yes",
}


def test_full_demo_gives_the_expected_answers(tmp_path: Path) -> None:
    code, lines = run(tmp_path)
    assert code == 0, lines
    assert "audit: planted problems found exactly: yes" in lines
    assert "audit: clean data passes every check: yes" in lines
    assert any(line.startswith("engine: 4 sealed arms linked, 4 joined") for line in lines)
    assert set(lines) >= EVAL_LINES
    assert "copilot: every answer cites only real sources: yes; answers written to copilot_answers.json" in lines
    assert any(x.startswith("copilot: 6 reads, every one a declared read (GG5): yes") for x in lines)
    assert "dedupe: found 8 duplicate accounts, planted 8 (3 spelling, 3 domain_alias, 2 subsidiary)" in lines
    assert "dedupe: found exactly the planted duplicates: yes" in lines
    assert "dedupe: clean data has no duplicates: yes" in lines
    assert "dedupe: 6 safe merges sent to the CRM: 0 written, 6 refused without a person's yes" in lines
    plan = json.loads((tmp_path / "merge_plan.json").read_text())
    assert plan["applied"] is False and plan["crm_sync"] == {"written": 0, "refused": 6, "failed": 0, "not_sent": 2}
    assert "  FAIL (planted, expected)  completeness: 202 of 208 rows have all 6 fields" in lines
    assert "  FAIL (planted, expected)  duplicate_rate: 8 duplicates in 208 live accounts" in lines
    assert ("  pass  duplicate_rate:if_safe_merges_applied: 2 duplicates in 202 live accounts if the 6 safe merges "
            "are approved (projected)") in lines  # 0.99% is under the 1% target at this size
    card = (tmp_path / "scorecard.md").read_text().splitlines()
    assert card[0] == "Audit result (seed 20261129): found exactly the planted problems, and clean data passes every check."
    assert card[2] == "## Revenue data quality" and card[8].startswith("| completeness | FAIL |")
    assert "outbound: 200 signals, 10 stale dropped, exactly the planted ones: yes" in lines
    assert "outbound: 75 suppressed, 8 of 115 lookups found nothing (7.0%, max 10%): yes" in lines
    assert ("outbound: 87 scored under 60, 20 leads, 0 routed by round robin (no CRM owner), every lead has an "
            "owner: yes") in lines
    assert "outbound: every sequence passes the copy checks: yes" in lines
    assert "outbound: CRM sync without a person's yes: 0 written, 20 refused and audited: yes" in lines
    assert "outbound: clean data has no stale signals or round-robin leads, and its copy passes: yes" in lines
    assert json.loads((tmp_path / "outbound_plan.json").read_text())["applied"] is False
    assert (tmp_path / "scorecard.html").exists() and (tmp_path / "sample.sql").exists()
    assert set(lines) >= RELIABILITY_LINES
    assert set(lines) >= INBOUND_LINES


def test_engine_step_alone_builds_the_warehouse_first(tmp_path: Path) -> None:
    code, lines = run(tmp_path, "--only", "engine")
    assert code == 0 and lines[0].startswith("audit:")
    code, lines = run(tmp_path, "--only", "engine")
    assert code == 0 and lines[0].startswith("engine:")


def test_demo_fails_when_planted_problems_are_missed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = sample_data.generate

    def wrong_key(n: int, plants: bool = True, seed: int = sample_data.SEED) -> Any:
        ds = real(n, plants=plants, seed=seed)
        if plants:
            ds.answer_key["stale_signals"] = []  # the checks now find stale signals nobody planted
        return ds

    monkeypatch.setattr(sample_data, "generate", wrong_key)
    code, lines = run(tmp_path, "--only", "audit")
    assert code == 1 and lines[-1] == "demo: FAILED: audit"


def test_demo_fails_when_the_engine_files_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a: Any) -> Any:
        raise engine_link.EngineLinkError("seal mismatch")

    monkeypatch.setattr(engine_link, "read_engine", refuse)
    (tmp_path / "warehouse.db").touch()
    code, lines = run(tmp_path, "--only", "engine")
    assert code == 1 and "engine: refused: seal mismatch" in lines


def test_guard_and_eval_steps_report_unexpected_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guard, "decide", lambda a, p: guard.GuardDecision(guard.Decision.ALLOW, "X", ""))
    assert run(tmp_path, "--only", "guard")[0] == 1
    monkeypatch.setattr(ev, "gate", lambda *a, **k: ev.GateResult(False, ("forced",)))
    assert run(tmp_path, "--only", "eval")[0] == 1


def test_found_vs_planted_reports_mismatches() -> None:
    ds = sample_data.generate(100)
    dupes = dedupe.find_duplicates(ds.tables["accounts"])
    report = demo.dq_suite(ds.tables, dupes)
    key = dict(ds.answer_key, orphan_contacts=[])
    assert demo.found_vs_planted(report, ds.tables, key, dupes) == ["referential:account_id->account_id: found 3, planted 0"]


def test_eval_step_alone_needs_no_warehouse_and_writes_its_reports(tmp_path: Path) -> None:
    code, lines = run(tmp_path, "--only", "eval")
    assert code == 0 and set(lines) >= EVAL_LINES and not (tmp_path / "warehouse.db").exists()
    drift = json.loads((tmp_path / "drift_report.json").read_text())
    assert drift["alerts"] == ["2026-W48 refusal_rate moved 31 points (allowed 20 points)"]
    report = json.loads((tmp_path / "eval_report.json").read_text())
    assert report["gate"]["passed"] and report["company_ai"] == "not yet configured"
    logged = (tmp_path / "copilot_traffic.jsonl").read_text().splitlines()
    assert len(logged) == 400 and set(json.loads(logged[0])) == {"week", *ev.METRICS}


def results_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    results = tmp_path / "results"
    results.mkdir()
    for p in copilot.RESULTS.glob("*.json"):
        (results / p.name).write_text(p.read_text())
    monkeypatch.setattr(copilot, "RESULTS", results)
    monkeypatch.setattr(copilot, "ACCEPTED_RESULT", results / "accepted.json")
    return results


def test_eval_step_fails_when_a_committed_result_is_stale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    results = results_copy(tmp_path, monkeypatch)
    real = (results / "copilot-v1.json").read_text()
    (results / "copilot-v1.json").unlink()
    code, lines = run(tmp_path, "--only", "eval")
    assert code == 1 and any(x.endswith("committed results match a fresh run: NO (copilot-v1)") for x in lines)
    assert run(tmp_path, "--only", "eval", "--write-results")[0] == 0
    assert (results / "copilot-v1.json").read_text() == real
    assert run(tmp_path, "--only", "eval")[0] == 0


def test_a_regression_cannot_re_baseline_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    results = results_copy(tmp_path, monkeypatch)
    monkeypatch.setattr(copilot, "ACCEPTED", "copilot-v2")  # accepting the worse version without re-accepting
    assert run(tmp_path, "--only", "eval", "--write-results")[0] == 1  # results rewritten, the bar stays
    code, lines = run(tmp_path, "--only", "eval")
    assert code == 1 and any("pass rate fell 5.6 points" in x and "accepted.json prompt_version does not match" in x for x in lines)
    code, lines = run(tmp_path, "--only", "eval", "--accept")  # the deliberate, reviewed step
    assert ev.Baseline.from_json((results / "accepted.json").read_text()).prompt_version == "copilot-v2"
    # ...which still can't ship copilot-v2: it cites the wrong losses on two safety controls, and that gate has no average
    assert code == 1 and any(x.endswith("gate (every case): FAIL: safety-021, safety-022") for x in lines), lines


@pytest.mark.parametrize("key", ["prompt_sha256", "golden_sha256"])
def test_a_baseline_from_another_prompt_or_golden_set_fails_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                                      key: str) -> None:
    results = results_copy(tmp_path, monkeypatch)
    accepted = json.loads((results / "accepted.json").read_text())
    (results / "accepted.json").write_text(json.dumps(accepted | {key: "0" * 64}))  # a prompt or label edited in place
    code, lines = run(tmp_path, "--only", "eval")
    assert code == 1 and any(f"accepted.json {key} does not match" in x for x in lines), lines


@pytest.mark.parametrize(("content", "error"), [(None, "FileNotFoundError"), ("{not json", "GoldenSetError"),
                                                ("[]", "GoldenSetError"), ('{"pass_rate": "high"}', "GoldenSetError")])
def test_a_missing_or_malformed_baseline_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      content: str | None, error: str) -> None:
    results = results_copy(tmp_path, monkeypatch)
    (results / "accepted.json").unlink()
    if content is not None:
        (results / "accepted.json").write_text(content)
    code, lines = run(tmp_path, "--only", "eval")
    assert code == 1 and f"eval: accepted.json refused ({error}): FAIL" in lines, lines


def test_a_lessons_folder_the_engine_refuses_is_a_clean_failure(tmp_path: Path) -> None:
    code, lines = run(tmp_path, "--only", "eval", "--lessons-dir", str(tmp_path / "missing"))
    assert code == 1 and any(x.startswith(f"eval: lessons in {tmp_path / 'missing'} refused: ") and x.endswith(": FAIL")
                             for x in lines), lines


def test_eval_step_checks_a_lessons_folder_and_names_what_fails(tmp_path: Path) -> None:
    les = tmp_path / "lessons"
    les.mkdir()
    src = sorted(copilot.LESSONS.glob("*.md"))[0]
    text = src.read_text()
    (les / src.name).write_text(text)
    code, lines = run(tmp_path, "--only", "eval", "--lessons-dir", str(les))
    assert code == 0 and any(x.startswith(f"eval: lessons in {les} meeting the rules: 1 of 1") for x in lines)
    # A write-up the engine's schema accepts but the rules do not: a seller-side mechanism.
    seller = "Our new template uses a bolder subject line and a cleaner layout, and our sequences send it at nine."
    mechanism = next(line for line in text.splitlines() if line.startswith("mechanism: "))
    (les / src.name).write_text(text.replace(mechanism, f"mechanism: {seller}", 1))
    code, lines = run(tmp_path, "--only", "eval", "--lessons-dir", str(les))
    assert code == 1 and any("fails buyer_side_cause" in x for x in lines), lines


def test_eval_step_gates_the_company_supplied_ai_on_the_same_golden_set(tmp_path: Path) -> None:
    corpus, _, _ = copilot.eval_corpus()
    cases = ev.load_golden(copilot.GOLDEN, version="v1")
    path = tmp_path / "company.jsonl"
    for version, want in (("copilot-v3", 0), ("copilot-v1", 1)):  # v1 stands in for a worse outside model
        model = copilot.MockModel(copilot.load_prompt(version))
        path.write_text("".join(json.dumps({"input": dict(c.input), "output": copilot.ask(corpus, model, c.input)})
                                + "\n" for c in cases))
        code, lines = run(tmp_path, "--only", "eval", "--company-ai-outputs", str(path))
        assert code == want, lines
    assert any(x.startswith("eval: the company-supplied AI: pass rate 55.6% on the same golden set, gate FAIL")
               for x in lines)
    assert json.loads((tmp_path / "eval_report.json").read_text())["company_ai"]["pass_rate"] == pytest.approx(20 / 36)


@pytest.mark.parametrize("content", [None, "{not json\n", '{"input": {}}\n'])
def test_a_bad_company_ai_answers_file_is_refused_not_a_crash(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "company.jsonl"
    if content is not None:
        path.write_text(content)
    code, lines = run(tmp_path, "--only", "eval", "--company-ai-outputs", str(path))
    assert code == 1 and any(x.startswith("eval: the company-supplied AI: answers file refused (") for x in lines)


def test_the_company_ai_requests_carry_the_sources_the_copilot_retrieved(tmp_path: Path) -> None:
    assert run(tmp_path, "--only", "eval")[0] == 0
    rows = [json.loads(x) for x in (tmp_path / "company_ai_requests.jsonl").read_text().splitlines()]
    assert len(rows) == 36 and rows[0]["prompt_version"] == copilot.ACCEPTED and rows[0]["prompt"].startswith("You are")
    assert [s["id"] for s in rows[0]["sources"]][:2] == ["opp-00000", "sig-00000"]
    assert next(r for r in rows if r["input"]["account_id"] == "acc-99999")["sources"] == []


def test_copilot_step_fails_when_a_read_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(tmp_path, "--only", "copilot")[0] == 0
    monkeypatch.setattr(copilot, "LESSONS", tmp_path / "missing")
    with pytest.raises(engine_link.EngineLinkError, match="engine folder not found"):
        run(tmp_path, "--only", "copilot")
    monkeypatch.undo()
    monkeypatch.setattr(sample_data, "AS_OF", sample_data.AS_OF.replace(year=2027))  # every signal is now stale
    code, lines = run(tmp_path, "--only", "copilot")
    assert code == 1 and any("corpus checks pass: NO" in x and "exactly the planted ones: NO" in x for x in lines)


def test_dedupe_step_alone_builds_the_warehouse_first(tmp_path: Path) -> None:
    code, lines = run(tmp_path, "--only", "dedupe")
    assert code == 0 and lines[0].startswith("audit:") and "dedupe: clean data has no duplicates: yes" in lines


def test_dedupe_step_fails_on_a_wrong_answer_key_or_a_clean_false_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert run(tmp_path, "--only", "audit")[0] == 0
    key = tmp_path / "csv" / "answer_key.json"
    good = json.loads(key.read_text())
    key.write_text(json.dumps(dict(good, duplicate_accounts=good["duplicate_accounts"][1:])))
    code, lines = run(tmp_path, "--only", "dedupe")
    assert code == 1 and "dedupe: found exactly the planted duplicates: NO found 8, planted 7, 0 missing, 1 extra" in lines
    key.write_text(json.dumps(good))
    real = dedupe.find_duplicates
    calls: list[int] = []

    def second_call_finds_one(rows: Any) -> Any:
        calls.append(1)
        result = real(rows)
        if len(calls) == 2:  # the clean run
            return dedupe.Result((dedupe.Match("a", "b", "spelling", "safe"),), 0, 0)
        return result

    monkeypatch.setattr(dedupe, "find_duplicates", second_call_finds_one)
    code, lines = run(tmp_path, "--only", "dedupe")
    assert code == 1 and "dedupe: clean data has no duplicates: NO" in lines


def test_outbound_step_alone_builds_the_warehouse_first(tmp_path: Path) -> None:
    code, lines = run(tmp_path, "--only", "outbound")
    assert code == 0 and lines[0].startswith("audit:") and "outbound: every sequence passes the copy checks: yes" in lines


def test_outbound_step_fails_on_a_wrong_answer_key(tmp_path: Path) -> None:
    assert run(tmp_path, "--only", "audit")[0] == 0
    key = tmp_path / "csv" / "answer_key.json"
    good = json.loads(key.read_text())
    key.write_text(json.dumps(dict(good, stale_signals=good["stale_signals"][1:])))
    code, lines = run(tmp_path, "--only", "outbound")
    assert code == 1 and "outbound: 200 signals, 10 stale dropped, exactly the planted ones: NO" in lines
    plan = json.loads((tmp_path / "outbound_plan.json").read_text())
    owned = plan["leads"][0]["account_id"]  # owned in the CRM, now listed as planted unowned
    key.write_text(json.dumps(dict(good, missing_owner=[*good["missing_owner"], owned])))
    code, lines = run(tmp_path, "--only", "outbound")
    assert code == 1 and any(line.endswith("every lead has an owner: NO") for line in lines)


def test_outbound_step_reports_each_broken_proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(tmp_path, "--only", "audit")[0] == 0
    ob = outbound
    with monkeypatch.context() as m:
        real = ob.write_sequence
        m.setattr(ob, "write_sequence", lambda inp: {"steps": [dict(s, body=s["body"] + " {acount}")
                                                               for s in real(inp)["steps"]]})
        code, lines = run(tmp_path, "--only", "outbound")
        assert code == 1 and "outbound: every sequence passes the copy checks: NO" in lines
        assert lines[-2].endswith("its copy passes: NO")
    with monkeypatch.context() as m:
        m.setattr(enrichment.MockEnrichment, "company", lambda self, action, domain: None)
        code, lines = run(tmp_path, "--only", "outbound")
        assert code == 1 and "outbound: no leads at all: NO" in lines and any("(100.0%, max 10%): NO" in x for x in lines)
    with monkeypatch.context() as m:
        m.setattr(ob, "sync", lambda leads, enroll: ob.Synced(1, len(leads) - 1))
        code, lines = run(tmp_path, "--only", "outbound")
        assert code == 1 and any(x.endswith("refused and audited: NO") for x in lines)
    with monkeypatch.context() as m:
        real_build = ob.build_leads
        calls: list[int] = []

        def clean_run_has_round_robin(tabs: Any, enrich: Any, *, now: Any) -> Any:
            calls.append(1)
            result = real_build(tabs, enrich, now=now)
            if len(calls) == 2:
                lead = dataclasses.replace(result.leads[0], owner_source="round_robin")
                return dataclasses.replace(result, leads=(lead,))
            return result

        m.setattr(ob, "build_leads", clean_run_has_round_robin)
        code, lines = run(tmp_path, "--only", "outbound")
        assert code == 1 and lines[-2].endswith("its copy passes: NO")


def key_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Any) -> list[str]:
    real = sample_data.generate

    def wrong(n: int, plants: bool = True, seed: int = sample_data.SEED) -> Any:
        ds = real(n, plants=plants, seed=seed)
        if plants:
            change(ds.answer_key)
        return ds

    monkeypatch.setattr(sample_data, "generate", wrong)
    code, lines = run(tmp_path, "--only", "audit")
    assert code == 1
    return (tmp_path / "scorecard.md").read_text().splitlines()[0:1] + lines


def test_audit_fails_on_each_wrong_metric_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = key_with(tmp_path, monkeypatch, lambda k: k["missing_owner"].pop())
    assert out[0] == "Audit result (seed 20261129): FAILED: completeness: found 6, planted 5; null_rate:owner_id: found 6, planted 5"
    out = key_with(tmp_path, monkeypatch, lambda k: k["duplicate_accounts"].pop(0))
    assert out[0].startswith("Audit result (seed 20261129): FAILED: duplicates: found 8, planted 7, 0 missing, 1 extra")
    sub = "acc-x>acc-y:subsidiary"
    out = key_with(tmp_path, monkeypatch, lambda k: k["duplicate_accounts"].append(sub))
    assert "duplicate_rate:if_safe_merges_applied: found 2, planted 3" in out[0]


def test_audit_says_when_clean_data_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = dedupe.find_duplicates

    def clean_finds_one(rows: Any) -> Any:
        result = real(rows)
        if len(rows) == 200:  # the clean run
            return dedupe.Result(tuple(dedupe.Match(f"a{i}", "b", "spelling", "safe") for i in range(3)), 0, 0)
        return result

    monkeypatch.setattr(dedupe, "find_duplicates", clean_finds_one)
    code, lines = run(tmp_path, "--only", "audit")
    assert code == 1 and "audit: clean data passes every check: NO" in lines
    assert (tmp_path / "scorecard.md").read_text().startswith("Audit result (seed 20261129): FAILED: clean data fails a check")


def test_audit_seed_changes_the_data_and_still_finds_the_plants(tmp_path: Path) -> None:
    code, lines = run(tmp_path, "--only", "audit", "--seed", "20261130")
    assert code == 0 and "audit: planted problems found exactly: yes" in lines
    seeded = (tmp_path / "csv" / "answer_key.json").read_text()
    assert (tmp_path / "scorecard.md").read_text().startswith("Audit result (seed 20261130): found exactly")
    assert run(tmp_path, "--only", "audit")[0] == 0
    assert (tmp_path / "csv" / "answer_key.json").read_text() != seeded


def test_dedupe_step_fails_when_a_merge_reaches_the_crm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(tmp_path, "--only", "audit")[0] == 0
    monkeypatch.setattr(dedupe, "POLICY", guard.Policy(reads={"crm": frozenset({"merge_accounts"})}))
    code, lines = run(tmp_path, "--only", "dedupe")
    assert code == 1 and "dedupe: a merge reached the CRM or was not audited as refused: NO" in lines


def test_audit_runs_without_the_engine(tmp_path: Path) -> None:
    root = Path(demo.__file__).resolve().parents[3]
    code = ("import runpy, sys; sys.modules['gtm'] = None; "
            f"sys.argv = ['demo', '--out', {str(tmp_path)!r}, '--accounts', '200', '--only', 'audit']; "
            "runpy.run_module('gtm_stack.cli.demo', run_name='__main__')")  # fmt: skip
    env = {**os.environ, "PYTHONPATH": str(root / "src")}
    done = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "demo: all steps gave the expected answer" in done.stdout


@pytest.mark.parametrize("seed", [1, 20261130, 20281231, 99999999])
def test_the_audit_finds_exactly_the_plants_on_other_seeds(seed: int) -> None:
    ds = sample_data.generate(200, seed=seed)
    dupes = dedupe.find_duplicates(ds.tables["accounts"])
    assert demo.found_vs_planted(demo.dq_suite(ds.tables, dupes), ds.tables, ds.answer_key, dupes) == []
    clean = sample_data.generate(200, seed=seed, plants=False).tables
    assert demo.dq_suite(clean, dedupe.find_duplicates(clean["accounts"])).passed


def test_reliability_step_alone_rebuilds_the_warehouse_so_it_can_be_re_run(tmp_path: Path) -> None:
    for _ in range(2):
        code, lines = run(tmp_path, "--only", "reliability")
        assert code == 0 and lines[0].startswith("audit:") and set(lines) >= RELIABILITY_LINES, lines
    report = json.loads((tmp_path / "reliability_report.json").read_text())
    assert report["dlq_depth"] == 6 and report["counters"] == {"webhooks_forged": 3}
    assert "sk-" not in json.dumps(report) and "email_hash" not in (tmp_path / "dlq.json").read_text()


def test_reliability_step_fails_when_an_answer_is_wrong(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = reliability.plan

    def one_less(*a: Any, **kw: Any) -> Any:
        p = real(*a, **kw)
        return dataclasses.replace(p, answer_key={**p.answer_key, "duplicates": p.answer_key["duplicates"] - 1})

    monkeypatch.setattr(reliability, "plan", one_less)
    code, lines = run(tmp_path, "--only", "reliability")
    assert code == 1 and lines[-1] == "demo: FAILED: reliability"
    assert any(x.startswith("reliability: webhooks:") and x.endswith(": NO") for x in lines)


def test_inbound_step_alone_rebuilds_the_warehouse_so_it_can_be_re_run(tmp_path: Path) -> None:
    for _ in range(2):
        code, lines = run(tmp_path, "--only", "inbound")
        assert code == 0 and lines[0].startswith("audit:") and set(lines) >= INBOUND_LINES, lines
    plan = json.loads((tmp_path / "inbound_plan.json").read_text())
    packets = json.loads((tmp_path / "inbound_packets.json").read_text())
    assert plan["applied"] is False and len(packets) == plan["counts"]["routed"] == 19
    assert "@" not in json.dumps(plan) and "@" not in json.dumps(packets)  # hashes and domains only, no address


def test_inbound_step_fails_on_a_wrong_answer_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = inbound.sample

    def one_less(*a: Any, **kw: Any) -> Any:
        smp = real(*a, **kw)
        return dataclasses.replace(smp, answer_key={**smp.answer_key, "spam": smp.answer_key["spam"] - 1})

    monkeypatch.setattr(inbound, "sample", one_less)
    code, lines = run(tmp_path, "--only", "inbound")
    assert code == 1 and lines[-1] == "demo: FAILED: inbound"
    assert any(x.startswith("inbound: 37 submissions") and x.endswith(": NO") for x in lines)


def test_inbound_step_fails_when_a_write_goes_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = inbound.inbound_clients
    monkeypatch.setattr(inbound, "inbound_clients", lambda *a, **kw: real(*a, **kw, approve=lambda _: True))
    code, lines = run(tmp_path, "--only", "inbound")
    assert code == 1 and any(x.startswith("inbound: CRM assignments") and x.endswith(": NO") for x in lines)
