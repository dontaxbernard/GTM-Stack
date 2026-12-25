"""`make crm-load` at a terminal, against a simulated CRM. Every company and person here is made up."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from gtm_stack.cli import crm_cleanup, crm_load
from gtm_stack.core.client import Response
from gtm_stack.crm_writeback import load_run
from tests.crm_writeback.load_desk import APPROVER, ENV, Office, csv_text
from tests.crm_writeback.test_load_matching import ANA, BOTH, DEAL
from tests.crm_writeback.test_load_run import people


def run(o: Office, *args: str, ask: Callable[[str], str] | None = None, person: bool = True) -> tuple[int, str]:
    """The command's exit code and all it printed. By default, the approver reads and types what is asked."""
    said: list[str] = []

    def types(question: str) -> str:
        said.append(question)
        return APPROVER if "Step 1" in question else question.split("type ")[-1].rstrip(": ")

    code = crm_load.main(["--tenant", "acme", "--crm", o.crm, "--db", str(o.home / "warehouse.db"), "--out",
                          str(o.home), *args], env=ENV, transport=o.w, say=said.append, ask=ask or types,
                         interactive=lambda: person, sleep=lambda s: None)  # fmt: skip
    return code, "\n".join(said)


def planned(o: Office, text: str, *more: str) -> tuple[str, str]:
    code, said = run(o, "--plan", str(o.file(text)), *more)
    assert code == 0, said
    return said.split("plan ")[1].split(";")[0], said


@BOTH
def test_plan_then_two_answers_then_every_record_is_in(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.person("Anna", email="ana@birch.example", at=o.firm())
    bo = ANA | {"First Name": "Bo", "Email": "bo@birch.example", "Industry": "Steel", "Shoe Size": "42"}
    no = {"First Name": "", "Last Name": "", "Company": "", "Website": "", "Email": "", "Do Not Contact": "yes"}
    run_id, said = planned(o, csv_text(bo, ANA, no, DEAL))
    for words in ("nothing in the CRM changed", "contacts: 1 to add, 0 already there, 1 need your answer, 1 not loaded",
                  "1 field(s) of records already there would change", "columns not loaded: leads.csv: Shoe Size",
                  "WARNING: 1 row(s) that ask to be left alone", "type same or new in the decision column",
                  f"ARGS='--apply {run_id}'"):
        assert words in said, said
    code, said = run(o, "--apply", run_id)
    assert code == 0, said
    for words in ("2 new record(s) and 1 changed field(s)", "add contact 'Bo Ruiz' at Birch Labs (leads-row-2)",
                  "change company Birch Labs", "ARE YOU SURE?", "type ADD 2 AND CHANGE 1", "Nothing has changed yet",
                  f"applied {run_id}: 2 added and read back whole, 1 field(s) changed"):
        assert words in said, said
    assert {x["first"] for x in o.all("contacts")} == {"Anna", "Bo"}
    health = json.loads((tmp_path / "health" / "crm-load-latest.json").read_text())
    assert (health["job"], health["ok"]) == ("crm-load", True)


def test_a_plan_with_nothing_to_do_offers_no_next_step(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    o.person(email="ana@birch.example", at=o.firm())
    _, said = planned(o, csv_text(ANA))
    assert "--apply" not in said


def test_a_long_list_is_cut_on_the_screen_only(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    odd = {f"Odd {i}": "x" for i in range(crm_cleanup.SHOWN + 3)}
    _, said = planned(o, csv_text(ANA | odd))
    assert "and 3 more" in said
    run_id, _ = planned(o, people(40))
    _, said = run(o, "--apply", run_id)
    assert f"... and {120 - crm_cleanup.SHOWN} more in {load_run.ADD_CSV}" in said


def test_progress_is_told_on_a_long_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crm_load, "TELL", 2)
    o = Office("hubspot", tmp_path)
    run_id, _ = planned(o, people(150))
    assert "  100 of 450 ..." in run(o, "--apply", run_id)[1]


@pytest.mark.parametrize(("answers", "why"), [
    (("Bo Lee", ""), "that is not the approver"), ((APPROVER, ""), "not confirmed; nothing changed"),
    ((APPROVER, "yes"), "not confirmed; nothing changed"),
])  # fmt: skip
def test_anything_but_both_right_answers_sends_nothing(tmp_path: Path, answers: tuple[str, str], why: str) -> None:
    o = Office("hubspot", tmp_path)
    run_id, _ = planned(o, csv_text(ANA))
    typed = iter(answers)
    code, said = run(o, "--apply", run_id, ask=lambda q: next(typed))
    assert (code, why in said, o.w.creates) == (1, True, 0), said
    assert f"--apply {run_id}" in said


def test_a_program_cannot_say_yes(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    run_id, _ = planned(o, csv_text(ANA))
    code, said = run(o, "--apply", run_id, person=False)
    assert (code, "a person must confirm at a terminal" in said, o.w.creates) == (1, True, 0)


def test_a_stop_says_what_is_unsure_and_the_check_settles_it(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    run_id, _ = planned(o, csv_text(ANA))
    o.w.trouble = lambda what, rows: "lost"
    code, said = run(o, "--apply", run_id)
    assert code == 1
    for words in ("stopped: the CRM did not answer", "1 change(s) are not settled. After 10 minutes",
                  f"ARGS='--check {run_id}'", "to go on, plan the same files again"):
        assert words in said, said
    code, said = run(o, "--check", run_id)
    assert (code, "not settled" in said) == (1, True)


def test_a_record_that_came_out_another_way_is_said(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    run_id, _ = planned(o, csv_text(ANA))
    real = o.w.put
    o.w.put = lambda kind, values, company="", i="": real(  # type: ignore[method-assign]
        kind, values | {"name": "x"}, company, i)  # fmt: skip
    code, said = run(o, "--apply", run_id)
    assert (code, "1 added record(s) need a look" in said) == (1, True), said


def test_options_reach_the_plan(tmp_path: Path) -> None:
    o = Office("salesforce", tmp_path)
    o.person(email="ana@birch.example", at=o.firm(trade="Steel"))
    mapping = tmp_path / "map.toml"
    mapping.write_text('[csv.stages]\n"Handshake" = "Proposal"\n')
    text = csv_text(DEAL | {"Industry": "Foods", "Amount": "€5", "Close Date": "03/04/2026", "Deal Stage": "Handshake"},
                    ANA | {"Phone": "415-555-0101"})  # fmt: skip
    _, said = planned(o, text, "--replace", "accounts.industry", "--fill-details", "--dates", "dmy", "--currency",
                      "EUR", "--mapping", str(mapping))  # fmt: skip
    assert "deals: 1 to add" in said
    assert "2 field(s) of records already there would change; 0 value(s) differ" in said


@pytest.mark.parametrize("args", [
    (), ("--plan", "a.csv", "--apply", "x"), ("--plan", "a.csv", "--replace", "contacts.email"),
    ("--plan", "a.csv", "--dates", "ymd"),
])  # fmt: skip
def test_odd_arguments_are_refused(tmp_path: Path, args: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        run(Office("hubspot", tmp_path), *args)
    assert "usage" in capsys.readouterr().err


@pytest.mark.parametrize("run_id", ["../../x", "20261224T000000Z-000000"])
def test_an_unknown_run_is_refused_in_words(tmp_path: Path, run_id: str) -> None:
    code, said = run(Office("hubspot", tmp_path), "--apply", run_id)
    assert (code, "crm-load: refused:" in said) == (1, True)


def test_a_refused_key_says_so(tmp_path: Path) -> None:
    o = Office("hubspot", tmp_path)
    o.w.answer = lambda *a: Response(401, {}, b"{}")  # type: ignore[method-assign]
    code, said = run(o, "--plan", str(o.file(csv_text(ANA))))
    assert (code, "crm-load:" in said, "Traceback" in said) == (1, True, False), said


@pytest.mark.parametrize("err", [EOFError, KeyboardInterrupt])
def test_ctrl_c_at_a_question_means_no(tmp_path: Path, err: type[BaseException]) -> None:
    o = Office("hubspot", tmp_path)
    run_id, _ = planned(o, csv_text(ANA))

    def ask(question: str) -> str:
        raise err

    code, said = run(o, "--apply", run_id, ask=ask)
    assert (code, o.w.creates) == (1, 0)
    assert "refused: stopped, and nothing was sent. The command has stopped. To start again: make crm-load" in said
