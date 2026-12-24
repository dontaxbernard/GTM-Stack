"""A small, fixed part of the stress test on every run (`python -m tests.revenue.stress` runs the rest), and proof that it
notices when the list is wrong."""

import re
from collections.abc import Callable
from typing import Any

import pytest

from gtm_stack import revenue
from tests.revenue import stress


def test_made_up_crms_give_the_list_worked_out_another_way() -> None:
    runs, held, wrong, prints = stress.batch((0, 900, False))
    assert wrong == [] and runs == 900 and len(prints) > 890
    assert min(held[c] for c in stress.CRMS) == 300 and held["listed"] > 1000


def test_the_same_list_comes_out_of_the_database_and_the_command() -> None:
    assert stress.batch((900, 960, True))[2] == []


def test_the_program_reports_its_runs(capsys: pytest.CaptureFixture[str]) -> None:
    assert stress.main(["--runs", "40", "--workers", "2"]) == 0
    said = capsys.readouterr().out
    assert said.startswith("40 runs (40 different CRMs)") and "wrong: 0 runs" in said


def rules(**kw: int) -> Callable[[pytest.MonkeyPatch], None]:
    real = revenue.find

    def find(tables: Any, *, rules: revenue.Rules, **rest: Any) -> revenue.Found:
        return real(tables, rules=revenue.Rules(**(vars(rules) | kw)), **rest)

    return lambda mp: mp.setattr(revenue, "find", find)


def never(name: str, answer: Any) -> Callable[[pytest.MonkeyPatch], None]:
    return lambda mp: mp.setattr(revenue._Finder, name, lambda *_, **__: answer)


BUGS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "a quiet deal found a day late": rules(quiet=31), "a lost deal called a day early": rules(lost_after=89),
    "a lead kept a day too long": rules(lead_after=3), "the oldest off by one": rules(oldest=541),
    "twins never noticed": never("twins", []), "people who asked to stop are kept": never("is_stopped", False),
    "a company that asked to stop is kept": never("all_stopped", False), "test records kept": never("is_test", False),
    "loss reasons ignored": lambda mp: mp.setattr(revenue, "dead_end", lambda _: False),
    "lead statuses ignored": lambda mp: mp.setattr(revenue, "worked", lambda _: False),
    "words for later ignored": lambda mp: mp.setattr(revenue, "NOT_YET", re.compile("(?!)")),
    "unreadable dates read as none": lambda mp: mp.setattr(revenue, "UNREADABLE", "no such mark"),
}  # fmt: skip


@pytest.mark.parametrize("bug", BUGS)
def test_a_planted_bug_is_noticed(bug: str, monkeypatch: pytest.MonkeyPatch) -> None:
    BUGS[bug](monkeypatch)
    assert stress.batch((0, 1200, False))[2]
