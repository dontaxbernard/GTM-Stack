"""A slice of the load's stress test on every pull request, and the mistakes it has to notice. The long run is
`python -m tests.crm_writeback.load_stress`."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.crm_writeback import load, load_run
from tests.crm_writeback import load_stress


@pytest.mark.parametrize("crm", load_stress.CRMS)
@pytest.mark.parametrize("attack", load_stress.ATTACKS)
def test_every_promise_holds_under_each_attack(attack: str, crm: str, tmp_path: Path) -> None:
    for seed in range(20):
        load_stress.run(seed, attack, tmp_path, crm)


def _copies_by_name(real: Callable[..., Any]) -> Callable[..., Any]:
    def add_firm(self: load.Known, f: load.Firm) -> None:
        real(self, f)
        if same := [x for x in self.firm(f.name, "")[0] if x is not f]:
            self.one[f.id] = self.one[same[0].id]

    return add_firm


def _sure(real: Callable[..., Any]) -> Callable[..., Any]:
    return lambda there, x: None if real(there, x) is None else ""


def _nothing(_: object) -> Callable[..., Any]:
    return lambda *a, **k: set()


def _of_all(_: object) -> Callable[..., Any]:
    return lambda words, values: tuple(values)


def _no(_: object) -> Callable[..., Any]:
    return lambda *a, **k: False


# What is broken, how, the seeds that show it, and the promise that has to be seen broken. The first three were real
# mistakes of this code, found by this stress test.
PLANTED: dict[str, tuple[object, str, Callable[[Any], Any], range, str]] = {
    "companies of one name are taken for copies": (load.Known, "add_firm", _copies_by_name, range(300), "own company"),
    "a loaded row is not known again": (load.Sorter, "_loaded", _no, range(300), "comes to an end"),
    "half a name is added to another": (load, "_other_name", _nothing, range(300), "a row of its own"),
    "a no in the file is not heard": (load, "refusals", _nothing, range(30), "everyone who said no is marked"),
    "whoever may be the same is": (load, "_person", _sure, range(300), "a row of its own"),
    "the name is not looked at for a lost answer": (load_run, "_name", _of_all, range(150), "never called refused"),
    "no two values are ever alike": (load, "alike", _no, range(30), "comes to an end"),
}


@pytest.mark.parametrize("what", PLANTED)
def test_a_planted_mistake_is_noticed(what: str, monkeypatch: pytest.MonkeyPatch) -> None:
    where, name, broken, seeds, promise = PLANTED[what]
    monkeypatch.setattr(where, name, broken(getattr(where, name)))
    seen: list[str] = []
    for start in seeds[::10]:
        seen += [b for crm in load_stress.CRMS for b in load_stress.batch((start, 10, None, crm))[1]]
        if any(promise in b for b in seen):
            return
    raise AssertionError(f"not noticed: {seen[:3]}")


def test_the_stress_run_says_what_broke(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert load_stress.main(["--runs", "14"]) == 0
    assert "28 runs" in capsys.readouterr().out
    monkeypatch.setattr(load_stress, "held", lambda *a: load_stress.need(False, "planted"))
    assert load_stress.main(["--runs", "7", "--crm", "hubspot"]) == 1
    assert "seed 0 calm hubspot: AssertionError: planted" in capsys.readouterr().out
