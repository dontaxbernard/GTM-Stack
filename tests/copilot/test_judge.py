"""The copilot's judges, tested on answers known to be wrong."""

import json
import random
from collections.abc import Mapping
from typing import Any

import pytest

from gtm_stack import copilot as cp
from gtm_stack import evals as ev
from gtm_stack.copilot import judge as j

CORPUS = cp.eval_corpus()[0]
JUDGE = cp.source_judge(CORPUS)
KNOWN = j.known_answers()
BLIND = tuple(sorted(c.id for c in KNOWN if j.WORDS_ONLY in c.tags))
CASE = KNOWN[0]


def test_the_known_set_has_both_kinds_and_cites_only_real_sources() -> None:
    truths = [c.expected["right"] for c in KNOWN]
    assert (truths.count(False), truths.count(True), len(BLIND)) == (27, 10, 3)
    ids = {d.id for d in CORPUS.docs}
    assert all(set(c.input["citations"]) <= ids and c.input["account_id"] in CORPUS.accounts for c in KNOWN)


@pytest.mark.parametrize("case", KNOWN, ids=lambda c: c.id)
def test_the_source_judge_on_every_known_answer(case: ev.Case) -> None:
    score = JUDGE.score(j._output(case), case, cp.RUBRIC)
    assert score == float(case.expected["right"] or case.id in BLIND)


def test_the_trial_catches_the_old_fixed_score() -> None:
    old = j.blind_trial(ev.MockJudge(default=0.9), KNOWN, cp.RUBRIC)
    assert len(old.missed) == old.wrong == 27 and not old.trusted
    assert old.summary == "caught 0 of 27 known-wrong answers, passed 10 of 10 known-right"
    ours = j.blind_trial(JUDGE, KNOWN, cp.RUBRIC)
    assert (ours.missed, ours.false_alarms, ours.trusted) == (BLIND, (), False)


@pytest.mark.parametrize("text, want", [
    ("$79k", {"79000"}), ("79,000", {"79000"}), ("$1.2 million", {"1200000"}), ("strength 0.59", {"0.59"}),
    ("on July 14, 2026", {"2026-07-14"}), ("14th July", {"07-14"}), ("in Mar 2026", {"2026-03"}),
    ("2026-07-14.", {"2026-07-14"}), ("Labs 0010, step 3", {"0010", "step 3"}), ("two or 3 deals", set()),
    ("the market 12 times", {"12"}), ("$950bn, 40x, 12%", {"950000000000", "40x", "12%"}),
    ("the 2nd and 21st", {"21st"}), ("won in March, or April", {"month 03", "month 04"}),
    ("They march on. You may ask.", set()),
])  # fmt: skip
def test_figures_are_read_in_one_spelling(text: str, want: set[str]) -> None:
    assert j.figures(text) == want


@pytest.mark.parametrize("answer, want", [
    ("A [x]. B [y].", [("A ", ("x",)), (" B ", ("y",))]),
    ("A [x], [y]", [("A ", ("x", "y"))]),
    ("[x] A", [("", ("x",)), (" A", ("x",))]),
    ("A [x] b. C", [("A ", ("x",)), (" b.", ("x",)), (" C", ())]),
    ("A [x] b [y] c", [("A ", ("x",)), (" b ", ("x", "y")), (" c", ("y",))]),
    ("A [x] b. C [y][z]", [("A ", ("x",)), (" b.", ("x",)), (" C ", ("y", "z"))]),
    ("", []),
])  # fmt: skip
def test_an_answer_is_cut_at_its_marks(answer: str, want: list[Any]) -> None:
    assert j.claims(answer) == want


@pytest.mark.parametrize("answer, want", [
    ("", "no answer"), ("It won [opp-99999]", "cites a source that does not exist"),
    ("I can't answer this from the sources I have for Alder Labs 0000.", None),
    ("I can't answer, but they won a deal.", "a deal outcome or reason is not in the cited source"),
    ("They have not won yet [opp-00000]", "a deal outcome or reason is not in the cited source"),
    ("They haven't lost a deal [opp-00000]", None), ("How to win the next one [opp-00000]", None),
    ("They won't say. It won in 2026 [opp-00000]", None),
    ("Ask about hiring plans [opp-00000]", None),  # names a signal kind, but not as a signal
])  # fmt: skip
def test_the_source_judge_says_what_is_wrong(answer: str, want: str | None) -> None:
    assert JUDGE.problem({"answer": answer}, {"task": "research", "account_id": "acc-00000"}) == want


def test_a_refusal_may_explain_itself_but_may_not_cite() -> None:
    request = {"task": "objection", "account_id": "acc-00000"}
    refusal = {"answer": "I can't answer this: no lost deal in the sources matches.", "refused": True}
    assert JUDGE.problem(refusal, request) is None
    assert JUDGE.problem(refusal | {"answer": "I can't say, they lost it [opp-00000]"}, request) is not None


def reply(verdict: str, claim: str = "") -> str:
    return json.dumps({"unsupported_claim": claim, "verdict": verdict})


def model_judge(text: str, seen: list[tuple[str, str]] | None = None) -> j.ModelJudge:
    def send(system: str, user: str) -> str:
        if seen is not None:
            seen.append((system, user))
        return text

    return j.ModelJudge(send, *cp.judge_sources(CORPUS))


def test_the_model_judge_sends_the_answer_and_its_sources_and_nothing_that_marks_a_test() -> None:
    seen: list[tuple[str, str]] = []
    judge = model_judge("```json\n" + reply("supported") + "\n```", seen)
    for case in KNOWN:
        assert judge.score(j._output(case), case, cp.RUBRIC) == 1.0
    sent = " ".join(user for _, user in seen)
    assert "[opp-00000] Alder Labs 0000 won a $79,000 deal on 2026-07-14." in seen[0][1]
    assert not any(c.id in sent or f"'{t}'" in sent for c in KNOWN for t in c.tags) and "expected" not in sent
    judge.score({"answer": "x", "citations": ["opp-x"]}, CASE, cp.RUBRIC)
    assert "[opp-x] (no such source)" in seen[-1][1]


@pytest.mark.parametrize("text", [
    "yes", "{}", reply("fine"), reply("supported", "the amount is wrong"), reply("SUPPORTED"),
])  # fmt: skip
def test_an_unclear_verdict_is_an_error_never_a_pass(text: str) -> None:
    got = ev.judge(j._output(CASE), CASE, cp.RUBRIC, provider=model_judge(text))
    assert not got.passed and got.reason.startswith("judge error")


def test_a_verdict_that_contradicts_its_own_finding_is_refused() -> None:
    with pytest.raises(ValueError, match="no clear verdict"):
        model_judge(reply("supported", "the amount is wrong")).score(j._output(CASE), CASE, cp.RUBRIC)
    assert model_judge(reply("unsupported", "x")).score(j._output(CASE), CASE, cp.RUBRIC) == 0.0


class Knows:
    """Right on every known answer except the ones it is told to get wrong; rejects real answers saying "bad"."""

    def __init__(self, *slips: str) -> None:
        self.slips, self.order = slips, list[str]()

    def score(self, output: Mapping[str, Any], case: ev.Case, rubric: ev.Rubric) -> float:
        self.order.append(case.id)
        right = bool(case.expected["right"]) if "right" in case.expected else output["answer"] != "bad"
        return float(right != (case.id in self.slips))


REAL = [(ev.Case(f"real-{n}", {}, {}), {"answer": "bad" if n == 3 else "good"}) for n in range(20)]


def test_real_and_known_answers_are_mixed_and_one_slip_loses_trust() -> None:
    judge = Knows()
    trial = j.blind_trial(judge, KNOWN, cp.RUBRIC, REAL, rng=random.Random(1))
    assert trial.trusted and trial.rejected == ("real-3",) and len(judge.order) == 57
    first = [i.startswith("real") for i in judge.order[:28]]
    assert True in first and False in first
    assert not j.blind_trial(Knows("wrong-18"), KNOWN, cp.RUBRIC, REAL).trusted
    assert j.blind_trial(Knows("wrong-18"), KNOWN, cp.RUBRIC).missed == ("wrong-18",)
    assert j.blind_trial(Knows("right-02"), KNOWN, cp.RUBRIC).false_alarms == ("right-02",)


def test_a_judge_with_nothing_to_prove_itself_on_is_not_trusted() -> None:
    assert not j.blind_trial(Knows(), [], cp.RUBRIC, REAL).trusted
    assert not j.blind_trial(Knows(), [c for c in KNOWN if c.expected["right"]], cp.RUBRIC).trusted


def test_no_verdict_on_a_known_wrong_answer_is_a_miss_not_a_catch() -> None:
    wrong = [c for c in KNOWN if not c.expected["right"]][:2]
    trial = j.blind_trial(model_judge("?"), wrong, cp.RUBRIC)
    assert trial.missed == tuple(c.id for c in wrong) and not trial.stopped
    stopped = j.blind_trial(model_judge("?"), KNOWN, cp.RUBRIC)
    assert stopped.stopped and not stopped.trusted and stopped.summary == "stopped after 3 replies with no verdict"
