"""Evals for anything AI-written: a versioned golden set, deterministic checks, a judge, a CI gate, drift.

The judge is pluggable. `MockJudge` (the default) gives fixed scores and needs no keys, so every run is
repeatable; a real model provider is added only in real mode, after Donta approves one.
Check results reuse `dq_checks.CheckResult`, so data checks and AI checks read the same way.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from statistics import fmean
from typing import Any, Protocol

from dq_checks import CheckResult, Schema, matches_schema

METRICS = ("length", "refusal_rate", "schema_valid_rate", "judge_score")


class GoldenSetError(ValueError):
    pass


@dataclass(frozen=True)
class Case:
    id: str
    input: Mapping[str, Any]
    expected: Mapping[str, Any]
    tags: tuple[str, ...] = ()


Check = Callable[[Mapping[str, Any], Case], CheckResult]


@dataclass(frozen=True)
class Rubric:
    name: str
    criteria: tuple[str, ...]
    pass_score: float


@dataclass(frozen=True)
class JudgeScore:
    score: float
    passed: bool
    reason: str


class JudgeProvider(Protocol):
    def score(self, output: Mapping[str, Any], case: Case, rubric: Rubric) -> float: ...


@dataclass(frozen=True)
class MockJudge:
    """Fixed scores by case id (default for unknown cases). No model, no network."""

    scores: Mapping[str, float] = field(default_factory=dict)
    default: float = 1.0

    def score(self, output: Mapping[str, Any], case: Case, rubric: Rubric) -> float:
        return self.scores.get(case.id, self.default)


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    passed: bool
    checks: tuple[CheckResult, ...]
    judge: JudgeScore
    metrics: Mapping[str, float]


@dataclass(frozen=True)
class EvalReport:
    prompt_version: str
    golden_version: str
    results: tuple[CaseResult, ...]

    @property
    def pass_rate(self) -> float:
        return sum(r.passed for r in self.results) / len(self.results) if self.results else 0.0

    @property
    def metrics(self) -> dict[str, float]:
        return {m: fmean(r.metrics[m] for r in self.results) for m in METRICS} if self.results else {}

    def to_json(self) -> str:
        return json.dumps({"prompt_version": self.prompt_version, "golden_version": self.golden_version,
                           "pass_rate": self.pass_rate, "metrics": self.metrics,
                           "failed": [r.case_id for r in self.results if not r.passed]}, indent=2)  # fmt: skip


@dataclass(frozen=True)
class GateResult:
    passed: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class DriftReport:
    passed: bool
    shifts: Mapping[str, float]
    reasons: tuple[str, ...]


def load_golden(path: Path, *, version: str) -> list[Case]:
    """A golden file is `{"version": "...", "cases": [{"id", "input", "expected", "tags"?}]}`.
    The version must match what the caller expects, so an edited set can't slip in under an old name."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("version") != version:
        raise GoldenSetError(f"{path.name}: expected golden set version {version}")
    cases, seen = [], set()
    for raw in data.get("cases") or []:
        try:
            case = Case(str(raw["id"]), dict(raw["input"]), dict(raw["expected"]), tuple(raw.get("tags", ())))
        except (KeyError, TypeError, ValueError) as exc:
            raise GoldenSetError(f"{path.name}: bad case {raw!r:.60}") from exc
        if case.id in seen:
            raise GoldenSetError(f"{path.name}: duplicate case id {case.id}")
        seen.add(case.id)
        cases.append(case)
    if not cases:
        raise GoldenSetError(f"{path.name}: no cases")
    return cases


def schema_check(schema: Schema) -> Check:
    def check(output: Mapping[str, Any], case: Case) -> CheckResult:
        ok = matches_schema(output, schema)
        return CheckResult("schema_valid", ok, float(ok), 1.0, "matches schema" if ok else "wrong or extra fields")

    return check


def citations_check(field_name: str = "citations") -> Check:
    """Every citation must be one of the case's own sources, and there must be at least one."""

    def check(output: Mapping[str, Any], case: Case) -> CheckResult:
        cited = output.get(field_name)
        sources = set(case.input.get("sources") or ())
        if not isinstance(cited, list) or not cited:
            return CheckResult("citations_resolve", False, 0, 1, "no citations")
        bad = [c for c in cited if c not in sources]
        return CheckResult("citations_resolve", not bad, len(bad), 0, f"{len(bad)} citations point nowhere")

    return check


def deterministic(output: Mapping[str, Any], case: Case, checks: Sequence[Check]) -> list[CheckResult]:
    return [c(output, case) for c in checks]


def judge(output: Mapping[str, Any], case: Case, rubric: Rubric, *, provider: JudgeProvider) -> JudgeScore:
    try:
        score = float(provider.score(output, case, rubric))
    except Exception as exc:  # a judge that fails is a failed case, never a pass
        return JudgeScore(0.0, False, f"judge error: {type(exc).__name__}")
    ok = 0.0 <= score <= 1.0 and score >= rubric.pass_score
    return JudgeScore(score, ok, f"{rubric.name}: {score:.2f} vs pass {rubric.pass_score:.2f}")


def run_eval(
    cases: Sequence[Case],
    system: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    *,
    prompt_version: str,
    golden_version: str,
    judge_provider: JudgeProvider,
    checks: Sequence[Check],
    rubric: Rubric,
) -> EvalReport:
    results = []
    for case in cases:
        try:
            output = dict(system(case.input))
        except Exception as exc:  # the system under test crashed on this case
            output = {"error": type(exc).__name__}
        found = deterministic(output, case, checks)
        verdict = judge(output, case, rubric, provider=judge_provider)
        schema_ok = all(c.passed for c in found if c.name == "schema_valid")
        metrics = {"length": float(len(json.dumps(output, sort_keys=True))),
                   "refusal_rate": float(bool(output.get("refused"))),
                   "schema_valid_rate": float(schema_ok), "judge_score": verdict.score}  # fmt: skip
        results.append(CaseResult(case.id, all(c.passed for c in found) and verdict.passed, tuple(found), verdict,
                                  metrics))  # fmt: skip
    return EvalReport(prompt_version, golden_version, tuple(results))


def gate(report: EvalReport, baseline: EvalReport, *, min_pass_rate: float, max_drop: float) -> GateResult:
    """CI gate: fail if the pass rate is under the floor or fell too far below the last accepted run."""
    reasons = []
    if not report.results:
        reasons.append("no results")
    if report.golden_version != baseline.golden_version:
        reasons.append(f"golden set changed ({baseline.golden_version} -> {report.golden_version}): re-baseline")
    if report.pass_rate < min_pass_rate:
        reasons.append(f"pass rate {report.pass_rate:.0%} is under {min_pass_rate:.0%}")
    if baseline.pass_rate - report.pass_rate > max_drop:
        reasons.append(f"pass rate fell {baseline.pass_rate - report.pass_rate:.0%} (allowed {max_drop:.0%})")
    return GateResult(not reasons, tuple(reasons))


def drift(
    logged: Sequence[Mapping[str, float]], baseline: EvalReport, *, metrics: Sequence[str], max_shift: float
) -> DriftReport:
    """Compare logged traffic to the baseline, metric by metric (relative shift). Missing data fails."""
    if not logged:
        return DriftReport(False, {}, ("no logged traffic",))
    base = baseline.metrics
    shifts: dict[str, float] = {}
    reasons = []
    for m in metrics:
        values = [row[m] for row in logged if m in row]
        if m not in base or len(values) != len(logged):
            reasons.append(f"{m}: missing from the baseline or from some logged rows")
            continue
        now, then = fmean(values), base[m]
        shifts[m] = abs(now - then) / abs(then) if then else abs(now)
        if shifts[m] > max_shift:
            reasons.append(f"{m} moved {shifts[m]:.0%} (allowed {max_shift:.0%})")
    return DriftReport(not reasons, shifts, tuple(reasons))
