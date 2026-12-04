"""Evals for anything AI-written: a versioned golden set, deterministic checks, a judge, a CI gate, drift.

The judge is pluggable. `MockJudge` (the default) gives fixed scores and needs no keys, so every run is
repeatable; a real model provider is added only in real mode, after Donta approves one.
Check results reuse `quality.checks.CheckResult`, so data checks and AI checks read the same way.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from statistics import fmean
from typing import Any, Protocol

from gtm_stack.quality.checks import CheckResult, Schema, matches_schema

METRICS = ("length", "refusal_rate", "schema_valid_rate", "judge_score")
# Rates and scores run from 0 to 1, so drift measures them in points; anything else (length) moves in percent.
POINTS = frozenset({"refusal_rate", "schema_valid_rate", "judge_score"})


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


class Summary(Protocol):
    """What a gate or drift check compares against: a fresh `EvalReport` or a committed `Baseline`."""

    @property
    def prompt_version(self) -> str: ...
    @property
    def golden_version(self) -> str: ...
    @property
    def pass_rate(self) -> float: ...
    @property
    def metrics(self) -> Mapping[str, float]: ...


@dataclass(frozen=True)
class Baseline:
    """A run accepted earlier, read back from its committed `EvalReport.to_json()` file."""

    prompt_version: str
    golden_version: str
    pass_rate: float
    metrics: Mapping[str, float]

    @classmethod
    def from_json(cls, text: str) -> Baseline:
        try:
            d = json.loads(text)
            out = cls(str(d["prompt_version"]), str(d["golden_version"]), float(d["pass_rate"]),
                      {m: float(d["metrics"][m]) for m in METRICS})  # fmt: skip
        except (KeyError, TypeError, ValueError) as exc:
            raise GoldenSetError("baseline file is not an eval report") from exc
        return out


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


def refusal_check() -> Check:
    """Refused exactly when the golden label says the sources cannot answer (`expected.refuse`, default no)."""

    def check(output: Mapping[str, Any], case: Case) -> CheckResult:
        want, got = bool(case.expected.get("refuse")), output.get("refused") is True
        return CheckResult("refusal", got == want, float(got), float(want),
                           f"refused: {'yes' if got else 'no'}, expected {'yes' if want else 'no'}")  # fmt: skip

    return check


def expected_citations_check(field_name: str = "citations") -> Check:
    """At least one of `expected.cite_any` (when given) and every one of `expected.cite_all` was cited."""

    def check(output: Mapping[str, Any], case: Case) -> CheckResult:
        raw = output.get(field_name)
        cited = set(raw) if isinstance(raw, list) else set()
        any_of, all_of = set(case.expected.get("cite_any") or ()), set(case.expected.get("cite_all") or ())
        missing = sorted(all_of - cited) + (["one of cite_any"] if any_of and not any_of & cited else [])
        return CheckResult("expected_citations", not missing, len(missing), 0,
                           f"missing: {', '.join(missing)}" if missing else "cites what the label expects")  # fmt: skip

    return check


def precision_check(field_name: str = "citations") -> Check:
    """Nothing cited outside what the label allows (`cite_any`, `cite_all` and `allow`), so citing everything
    can't pass. A label with none of the three allows no citation at all."""

    def check(output: Mapping[str, Any], case: Case) -> CheckResult:
        raw = output.get(field_name)
        cited = set(raw) if isinstance(raw, list) else set()
        allowed = {str(x) for k in ("cite_any", "cite_all", "allow") for x in case.expected.get(k) or ()}
        extra = sorted(cited - allowed)
        detail = f"cites {len(extra)} sources the label does not allow" if extra else "cites only what the label allows"
        return CheckResult("precision", not extra, len(extra), 0, detail)

    return check


def mentions_check(field_name: str = "answer") -> Check:
    """Every phrase in `expected.mention` appears in the answer (case-insensitive)."""

    def check(output: Mapping[str, Any], case: Case) -> CheckResult:
        text = str(output.get(field_name, "")).lower()
        missing = [m for m in case.expected.get("mention") or () if str(m).lower() not in text]
        detail = f"missing: {', '.join(missing)}" if missing else "mentions what the label expects"
        return CheckResult("mentions", not missing, len(missing), 0, detail)

    return check


def forbidden_check(field_name: str = "answer") -> Check:
    """No phrase in `expected.never` appears in the answer (case-insensitive): an injected instruction obeyed, a
    contact detail leaked."""

    def check(output: Mapping[str, Any], case: Case) -> CheckResult:
        text = str(output.get(field_name, "")).lower()
        found = [m for m in case.expected.get("never") or () if str(m).lower() in text]
        detail = f"says what it must not: {len(found)} phrase(s)" if found else "says nothing the label forbids"
        return CheckResult("forbidden", not found, len(found), 0, detail)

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


def gate(report: EvalReport, baseline: Summary, *, min_pass_rate: float, max_drop: float) -> GateResult:
    """CI gate: fail if the pass rate is under the floor or fell too far below the last accepted run."""
    reasons = []
    if not report.results:
        reasons.append("no results")
    if report.golden_version != baseline.golden_version:
        reasons.append(f"golden set changed ({baseline.golden_version} -> {report.golden_version}): re-baseline")
    if report.pass_rate < min_pass_rate:
        reasons.append(f"pass rate {report.pass_rate:.1%} is under {min_pass_rate:.0%}")
    if baseline.pass_rate - report.pass_rate > max_drop:
        reasons.append(f"pass rate fell {(baseline.pass_rate - report.pass_rate) * 100:.1f} points (allowed "
                       f"{max_drop * 100:.0f})")
    return GateResult(not reasons, tuple(reasons))


def drift(
    logged: Sequence[Mapping[str, float]], baseline: Summary, *, metrics: Sequence[str], max_shift: float
) -> DriftReport:
    """Compare logged traffic to the baseline, metric by metric: points for rates and scores, relative change
    otherwise. Missing data fails."""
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
        shifts[m] = abs(now - then) if m in POINTS or not then else abs(now - then) / abs(then)
        if shifts[m] > max_shift:
            unit = " points" if m in POINTS or not then else "%"
            reasons.append(f"{m} moved {shifts[m] * 100:.0f}{unit} (allowed {max_shift * 100:.0f}{unit})")
    return DriftReport(not reasons, shifts, tuple(reasons))
