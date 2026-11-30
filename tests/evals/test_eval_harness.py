import json
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import evals as ev

RUBRIC = ev.Rubric("brief", ("grounded",), pass_score=0.7)
CHECKS = [ev.schema_check({"summary": str, "citations": list}), ev.citations_check()]


MOCK = ev.MockJudge()


def golden(tmp_path: Path, data: Any) -> Path:
    path = tmp_path / "g.json"
    path.write_text(json.dumps(data))
    return path


CASES: list[dict[str, Any]] = [
    {"id": "c1", "input": {"sources": ["s1"]}, "expected": {}, "tags": ["x"]},
    {"id": "c2", "input": {"sources": ["s2"]}, "expected": {}},
]


def test_load_golden(tmp_path: Path) -> None:
    cases = ev.load_golden(golden(tmp_path, {"version": "v1", "cases": CASES}), version="v1")
    assert [c.id for c in cases] == ["c1", "c2"] and cases[0].tags == ("x",)


@pytest.mark.parametrize(
    "data",
    [
        {"version": "v2", "cases": CASES},  # wrong version
        ["not", "a", "dict"],
        {"version": "v1", "cases": []},  # empty
        {"version": "v1", "cases": [{"id": "c1"}]},  # missing fields
        {"version": "v1", "cases": [{"id": "c1", "input": 3, "expected": {}}]},  # bad input
        {"version": "v1", "cases": [CASES[0], CASES[0]]},  # duplicate id
    ],
)
def test_load_golden_refuses_bad_sets(tmp_path: Path, data: Any) -> None:
    with pytest.raises(ev.GoldenSetError):
        ev.load_golden(golden(tmp_path, data), version="v1")


def good(inp: Any) -> dict[str, Any]:
    return {"summary": "ok", "citations": list(inp["sources"])}


def cases() -> list[ev.Case]:
    return [ev.Case(c["id"], c["input"], c["expected"]) for c in CASES]


def run(system: Any, judge: ev.JudgeProvider = MOCK, version: str = "p1", gv: str = "v1") -> ev.EvalReport:
    return ev.run_eval(cases(), system, prompt_version=version, golden_version=gv, judge_provider=judge,
                       checks=CHECKS, rubric=RUBRIC)


def test_good_system_passes_with_metrics() -> None:
    report = run(good)
    assert report.pass_rate == 1.0
    assert set(report.metrics) == set(ev.METRICS) and report.metrics["schema_valid_rate"] == 1.0
    assert json.loads(report.to_json())["failed"] == []


def test_deterministic_checks_catch_invented_fields_and_bad_citations() -> None:
    case = cases()[0]
    assert [r.passed for r in ev.deterministic({"summary": "x", "citations": ["s1"]}, case, CHECKS)] == [True, True]
    invented = ev.deterministic({"summary": "x", "citations": ["s1"], "ceo": "made up"}, case, CHECKS)
    assert [r.passed for r in invented] == [False, True]
    assert not ev.deterministic({"summary": "x", "citations": ["s9"]}, case, CHECKS)[1].passed
    assert not ev.deterministic({"summary": "x", "citations": []}, case, CHECKS)[1].passed
    assert not ev.deterministic({"summary": "x", "citations": "s1"}, case, CHECKS)[1].passed


def test_judge_failures_and_out_of_range_scores_fail() -> None:
    case = cases()[0]

    class Broken:
        def score(self, output: Any, case: Any, rubric: Any) -> float:
            raise RuntimeError("provider down")

    assert ev.judge({}, case, RUBRIC, provider=Broken()) == ev.JudgeScore(0.0, False, "judge error: RuntimeError")
    assert not ev.judge({}, case, RUBRIC, provider=ev.MockJudge(default=1.5)).passed
    assert not ev.judge({}, case, RUBRIC, provider=ev.MockJudge({"c1": 0.5})).passed
    assert ev.judge({}, case, RUBRIC, provider=ev.MockJudge({"c1": 0.7})).passed


def test_crashing_system_is_a_failed_case_not_a_crash() -> None:
    def crash(inp: Any) -> dict[str, Any]:
        raise KeyError("x")

    report = run(crash)
    assert report.pass_rate == 0.0 and report.metrics["schema_valid_rate"] == 0.0


def test_gate() -> None:
    base = run(good)
    assert ev.gate(base, base, min_pass_rate=0.9, max_drop=0.0).passed
    worse = run(good, ev.MockJudge({"c1": 0.1}))
    result = ev.gate(worse, base, min_pass_rate=0.9, max_drop=0.1)
    assert not result.passed and len(result.reasons) == 2
    assert not ev.gate(run(good, gv="v2"), base, min_pass_rate=0.0, max_drop=1.0).passed
    empty = ev.EvalReport("p", "v1", ())
    assert empty.pass_rate == 0.0 and empty.metrics == {}
    assert not ev.gate(empty, base, min_pass_rate=0.0, max_drop=1.0).passed


def test_drift() -> None:
    base = run(good)
    logged = [dict(r.metrics) for r in base.results]
    assert ev.drift(logged, base, metrics=ev.METRICS, max_shift=0.1).passed
    longer = [dict(m, length=m["length"] * 3) for m in logged]
    report = ev.drift(longer, base, metrics=["length"], max_shift=0.5)
    assert not report.passed and report.shifts["length"] == pytest.approx(2.0)
    # A metric that was zero in the baseline uses the absolute change.
    refusing = [dict(m, refusal_rate=1.0) for m in logged]
    assert not ev.drift(refusing, base, metrics=["refusal_rate"], max_shift=0.5).passed
    assert ev.drift(logged, base, metrics=["refusal_rate"], max_shift=0.0).passed


def test_drift_fails_closed_on_missing_data() -> None:
    base = run(good)
    assert not ev.drift([], base, metrics=ev.METRICS, max_shift=1.0).passed
    assert not ev.drift([{"length": 1.0}], base, metrics=["judge_score"], max_shift=1.0).passed
    assert not ev.drift([{"x": 1.0}], base, metrics=["x"], max_shift=1.0).passed


def test_refusal_expected_citations_and_mentions_checks() -> None:
    case = ev.Case("c", {}, {"refuse": False, "cite_any": ["a", "b"], "cite_all": ["l"], "mention": ["Price"]})
    out = {"answer": "the price is right", "citations": ["b", "l"], "refused": False}
    checks = [ev.refusal_check(), ev.expected_citations_check(), ev.mentions_check()]
    assert [r.passed for r in ev.deterministic(out, case, checks)] == [True, True, True]
    bad = {"answer": "nothing", "citations": "b", "refused": True}
    results = ev.deterministic(bad, case, checks)
    assert [r.passed for r in results] == [False, False, False]
    assert results[1].detail == "missing: l, one of cite_any" and results[2].detail == "missing: Price"
    refuse = ev.Case("r", {}, {"refuse": True})
    assert [r.passed for r in ev.deterministic({"refused": True}, refuse, checks)] == [True, True, True]


def test_baseline_reads_a_committed_report_and_gates_like_one() -> None:
    report = run(good)
    base = ev.Baseline.from_json(report.to_json())
    assert base.pass_rate == report.pass_rate and dict(base.metrics) == report.metrics
    assert ev.gate(report, base, min_pass_rate=0.9, max_drop=0.0).passed
    assert ev.drift([dict(r.metrics) for r in report.results], base, metrics=ev.METRICS, max_shift=0.0).passed
    for text in ("[]", "{}", '{"prompt_version": "p", "golden_version": "v1", "pass_rate": "x", "metrics": {}}', "nope"):
        with pytest.raises(ev.GoldenSetError):
            ev.Baseline.from_json(text)


def test_drift_measures_rates_in_points_and_length_in_percent() -> None:
    base = ev.Baseline("p", "v1", 1.0, {"length": 100.0, "refusal_rate": 0.1, "schema_valid_rate": 1.0,
                                        "judge_score": 0.9})
    rows = [{"length": 115.0, "refusal_rate": 0.15, "schema_valid_rate": 1.0, "judge_score": 0.9}]
    report = ev.drift(rows, base, metrics=ev.METRICS, max_shift=0.2)
    assert report.passed and report.shifts["refusal_rate"] == pytest.approx(0.05)  # 50% relative, 5 points
    worse = ev.drift([dict(rows[0], refusal_rate=0.35, length=150.0)], base, metrics=ev.METRICS, max_shift=0.2)
    assert worse.reasons == ("length moved 50% (allowed 20%)", "refusal_rate moved 25 points (allowed 20 points)")
