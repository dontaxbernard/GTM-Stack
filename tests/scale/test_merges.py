"""The big merge run of `merges`, on a small CRM with the same mess: every record is right afterwards, and planted
mistakes are noticed. The 40,000-lead run itself is `make stress-merges`."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.crm_writeback import cleanup
from gtm_stack.crm_writeback.twins import Twin
from tests.scale import merges

SMALL = 700


def trial(folder: Path, crm: str, plant: Callable[[merges.Cleanup], None] = lambda t: None,
          leads: int = SMALL) -> merges.Cleanup:  # fmt: skip
    t = merges.Cleanup(3, leads, crm, folder)
    plant(t)
    t.run()
    return t


@pytest.mark.parametrize("crm", ["hubspot", "salesforce"])
def test_every_record_is_right_after_every_merge(tmp_path: Path, crm: str) -> None:
    t = trial(tmp_path, crm)
    assert t.wrong == [] and len(t.w.merged) > 100
    assert any(n > 0 for k, n in t.count.items() if "kept 4 times" in k), t.count
    assert t.count["biggest cleanup, merges in one plan"] > 100 and t.count["cleanup tried"] > 0
    for mess in ("groups where one copy said leave me alone", "cleanup died, and went on", "edits by staff meanwhile",
                 "hours it waited for the CRM (not really waited here)"):  # fmt: skip
        assert t.count[mess] > 0, mess


def loses(t: merges.Cleanup) -> None:
    t.w.attack = "loses"


def changes_another(t: merges.Cleanup) -> None:
    old = t.w.on_merge

    def also() -> None:
        old()
        next(iter(t.w.recs["contacts"].values()))["Title" if t.old.crm == "salesforce" else "jobtitle"] = "changed"
        t.w.on_merge = old

    t.w.on_merge = also


def drops_another(t: merges.Cleanup) -> None:
    old = t.w.on_merge

    def also() -> None:
        old()
        t.w.delete("contacts", next(reversed(t.w.recs["contacts"])))
        t.w.on_merge = old

    t.w.on_merge = also


@pytest.mark.parametrize("crm", ["hubspot", "salesforce"])
@pytest.mark.parametrize(("plant", "seen"), [
    (loses, "a merged record has a value wherever one of its copies had one|everything linked to a record is still linked"),
    (changes_another, "a record nobody merged is as it was"),
    (drops_another, "every record is still there|only a merge takes a record away"),
])  # fmt: skip
def test_a_crm_that_misbehaves_is_noticed(tmp_path: Path, crm: str, plant: Any, seen: str) -> None:
    wrong = trial(tmp_path, crm, plant, 250 if plant is loses else SMALL).wrong
    assert all(any(one in w for w in wrong) for one in seen.split("|")), wrong


def circle(pairs: Any) -> Any:
    raise wb.WritebackError("refused")


@pytest.mark.parametrize(("at", "bad", "seen"), [
    ("cleanup.asks", lambda field, value: False, "leave me alone is never lost"),
    ("cleanup.LAST_LOOK", "somewhere-else.jsonl", "both records are saved before a merge"),
    ("cleanup.in_turn", circle, "a plan is only refused when nothing is left"),
    ("max_merges", lambda settings: 100, "one plan has every pair with a yes"),
    ("cleanup.a_few", lambda todo, found, n: todo, "a trial merges no more than it says"),
    ("twins._person", lambda a, b: Twin(a, b, True, "one name"), "a merge called safe joins one company, person or deal"),
    ("worklist.together", lambda pairs: list(range(1, 1 + len(list(pairs)))), "duplicates of each other share one number"),
    ("review_page.colors", lambda groups: dict.fromkeys(groups, 0), "neighboring groups differ in color"),
])  # fmt: skip
def test_a_cleanup_that_misbehaves_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, at: str, bad: Any,
                                              seen: str) -> None:  # fmt: skip
    where = cleanup.LAST_LOOK
    monkeypatch.setattr(f"gtm_stack.crm_writeback.{at}", bad)
    t = merges.Cleanup(3, SMALL, "hubspot", tmp_path)
    monkeypatch.setattr(merges, "LAST_LOOK", where)
    t.run()
    assert any(seen in w for w in t.wrong), t.wrong


def test_a_yes_skipped_for_what_our_own_merge_did_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The mistake a live run of 535 showed 13 times: a phone number an earlier merge filled in was taken for an edit."""
    monkeypatch.setattr(cleanup._Merging, "as_asked", lambda run, obj, p, now: run.planned[obj][p.via] if p.via else now)
    t = merges.Cleanup(5, SMALL, "salesforce", tmp_path)
    t.run()
    assert any("only skipped for something our own merges didn't do" in w for w in t.wrong), t.wrong


def test_the_command_fails_when_something_is_wrong(monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:  # fmt: skip
    assert merges.main(["--leads", "200", "--crm", "hubspot"]) == 0
    assert "seed 1 hubspot" in capsys.readouterr().out
    monkeypatch.setattr("gtm_stack.crm_writeback.cleanup.in_turn", circle)
    assert merges.main(["--leads", "200", "--crm", "hubspot"]) == 1
    assert "WRONG: seed 1 hubspot: a plan is only refused" in capsys.readouterr().out
