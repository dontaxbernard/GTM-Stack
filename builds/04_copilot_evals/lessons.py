"""Evals for the AI-written lesson write-ups from the engine's `/gtm` sessions, against the engine's own rules.

The three rules, as the owner's brief states them: the mechanism is at least 80 characters, it names a
buyer-side cause, and the lesson cites evidence. A write-up passes only if all three hold.

The checks are themselves checked: every golden write-up carries a person's label of which rules it breaks, and
`agreement` fails unless the checks reach exactly that answer on every write-up.
"""

from __future__ import annotations

# shortcut: the rules are taken from the brief, not read from the engine's source (private, not readable from this
# workspace); confirm them against the engine's `/gtm` skill at the next engine pin bump.
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import dq_checks as dq
import eval_harness as ev
import sample_data

GOLDEN = Path(__file__).resolve().parents[2] / "fixtures/eval/lessons-golden-v1.json"
GOLDEN_VERSION = "v1"
MIN_MECHANISM = 80
RUBRIC = ev.Rubric("lesson write-up", ("explains why the buyer responded", "backed by the engine's evidence"), 0.7)
# shortcut: a word list, not an understanding of the sentence: it finds a buyer and a cause word, not whether the
# cause is really on the buyer's side; a real judge (after approval) covers that.
BUYER = re.compile(r"\{\{\s*persona\s*\}\}|\b(buyers?|prospects?|customers?|they|their|"
                   + "|".join(re.escape(r.lower()) for r in sample_data.ROLES) + r")\b", re.I)  # fmt: skip
CAUSE = re.compile(r"\b(when|because|since|after|while|once|if)\b", re.I)


def _mechanism(output: Mapping[str, Any]) -> str:
    value = output.get("mechanism")
    return value if isinstance(value, str) else ""


def mechanism_length(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
    n = len(_mechanism(output).strip())
    return dq.CheckResult("mechanism_length", n >= MIN_MECHANISM, n, MIN_MECHANISM,
                          f"mechanism is {n} characters (at least {MIN_MECHANISM})")  # fmt: skip


def buyer_side_cause(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
    text = _mechanism(output)
    buyer, cause = bool(BUYER.search(text)), bool(CAUSE.search(text))
    missing = [w for w, ok in (("a buyer", buyer), ("a cause word", cause)) if not ok]
    return dq.CheckResult("buyer_side_cause", not missing, len(missing), 0,
                          f"mechanism lacks {' and '.join(missing)}" if missing else "names a buyer-side cause")


def cites_evidence(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
    """At least one evidence row, and every row names its decision and how many were delivered per arm."""
    rows = output.get("evidence")
    rows = rows if isinstance(rows, list) else []
    bad = [r for r in rows if not isinstance(r, Mapping) or not str(r.get("decision_id") or "").startswith("dec-")
           or not isinstance(r.get("delivered_per_arm"), int) or r["delivered_per_arm"] <= 0]  # fmt: skip
    ok = bool(rows) and not bad
    return dq.CheckResult("cites_evidence", ok, len(rows) - len(bad), 1,
                          f"{len(rows)} evidence rows, {len(bad)} without a decision id or a delivered count")


CHECKS: tuple[ev.Check, ...] = (mechanism_length, buyer_side_cause, cites_evidence)


def run(cases: Sequence[ev.Case]) -> ev.EvalReport:
    """The write-ups are already written, so the system under test just hands each one over."""
    return ev.run_eval(cases, lambda inp: dict(inp["lesson"]), prompt_version="gtm-session-export",
                       golden_version=GOLDEN_VERSION, judge_provider=ev.MockJudge(), checks=CHECKS, rubric=RUBRIC)


def agreement(report: ev.EvalReport, cases: Sequence[ev.Case]) -> dq.CheckResult:
    """Do the checks break exactly the rules a person labelled on each write-up?"""
    labels = {c.id: sorted(c.expected.get("fails") or ()) for c in cases}
    wrong = [r.case_id for r in report.results if sorted(x.name for x in r.checks if not x.passed) != labels[r.case_id]]
    n = len(report.results)
    return dq.CheckResult("label_agreement", bool(n) and not wrong, (n - len(wrong)) / n if n else 0.0, 1.0,
                          f"checks match the labels on {n - len(wrong)} of {n}"
                          + (f" (not on {', '.join(wrong)})" if wrong else ""))  # fmt: skip
