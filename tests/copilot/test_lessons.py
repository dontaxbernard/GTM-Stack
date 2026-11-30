from typing import Any

import pytest

from gtm_stack import evals as ev
from gtm_stack.copilot import lessons as L

CASES = ev.load_golden(L.GOLDEN, version=L.GOLDEN_VERSION)
CASE = CASES[0]
GOOD = dict(CASE.input["lesson"])


def failed(lesson: dict[str, Any]) -> list[str]:
    return [r.name for r in ev.deterministic(lesson, CASE, L.CHECKS) if not r.passed]


def test_the_golden_write_ups_and_the_checks_agree_with_the_labels() -> None:
    report = L.run(CASES)
    assert sum(r.passed for r in report.results) == 8 and len(CASES) == 14
    agree = L.agreement(report, CASES)
    assert agree.passed and agree.detail == (
        "checks match the labels on 12 of 12; known misses the word lists cannot catch: 2 of 2")


def test_the_known_misses_are_seller_side_text_the_word_lists_let_through() -> None:
    known = [c for c in CASES if "known-miss" in c.tags]
    assert [c.id for c in known] == ["gamed-they-when", "gamed-buyers-because"]
    for c in known:
        assert c.expected["fails"] == ["buyer_side_cause"] and failed(dict(c.input["lesson"])) == []
    plain = [c for c in CASES if "known-miss" not in c.tags]
    assert L.agreement(L.run(plain), plain).detail == "checks match the labels on 12 of 12"  # no known misses: no note


def test_agreement_fails_when_the_checks_and_a_label_disagree() -> None:
    relabelled = [ev.Case(CASE.id, CASE.input, {"fails": ["mechanism_length"]}), *CASES[1:]]
    agree = L.agreement(L.run(relabelled), relabelled)
    assert not agree.passed and f"(not on {CASE.id});" in agree.detail
    assert not L.agreement(ev.EvalReport("p", "v1", ()), []).passed


def test_each_rule_fails_on_its_own() -> None:
    assert failed(GOOD) == []
    assert failed(GOOD | {"mechanism": "When {{persona}} is busy, short wins."}) == ["mechanism_length"]
    seller = "Our new template uses a bolder subject line and a cleaner layout, and our sequences send it at nine."
    assert failed(GOOD | {"mechanism": seller}) == ["buyer_side_cause"]
    assert failed(GOOD | {"evidence": []}) == ["cites_evidence"]
    # "them" and "as" are not taken as a buyer and a cause (an earlier word list let this seller-side text pass).
    sneaky = "Changing the subject line to a question gets more replies from them, as the test showed in the A/B run."
    assert failed(GOOD | {"mechanism": sneaky}) == ["buyer_side_cause"]


@pytest.mark.parametrize(
    "evidence",
    [None, "dec-1", [{"decision_id": "x-1", "delivered_per_arm": 5}], [{"decision_id": "dec-1", "delivered_per_arm": 0}],
     [{"decision_id": "dec-1", "delivered_per_arm": "500"}], ["dec-1"], [{"delivered_per_arm": 5}]],
)
def test_evidence_must_name_a_decision_and_a_delivered_count(evidence: Any) -> None:
    assert failed(GOOD | {"evidence": evidence}) == ["cites_evidence"]


def test_a_missing_or_non_text_mechanism_fails_both_text_rules() -> None:
    assert failed({k: v for k, v in GOOD.items() if k != "mechanism"}) == ["mechanism_length", "buyer_side_cause"]
    assert failed(GOOD | {"mechanism": 42}) == ["mechanism_length", "buyer_side_cause"]
