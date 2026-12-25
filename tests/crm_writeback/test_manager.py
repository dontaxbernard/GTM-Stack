"""No merge without the manager's yes, whichever way in: the desk, the command line, a trial, a plan changed after the
yes. What they skip is left out everywhere, and the trail says who said what. Made-up records only."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.crm_writeback import cleanup, trail, worklist
from gtm_stack.crm_writeback import desk as api
from gtm_stack.data.lifecycle import sha256_file
from tests.crm_writeback import manager
from tests.crm_writeback.test_cleanup import CONFIRM, Desk, desk, seed  # noqa: F401 (a fixture)
from tests.crm_writeback.test_people import Office, hs, person  # noqa: F401 (a fixture)
from tests.crm_writeback.test_writeback import ENV


def opened(d: Desk) -> AbstractContextManager[api.Desk]:
    return api.opened("acme", "hubspot", db=d.db, out=d.out, env=ENV, transport=d.fake, sleep=d.waited.append)


@pytest.fixture
def office(desk: Desk) -> Iterator[Desk]:  # noqa: F811
    """A business whose manager answers only when a test says so."""
    desk.manager = False
    yield desk


def trails(d: Desk) -> list[dict[str, str]]:
    assert d.go("--approvals") == 0, d.lines
    return d.rows(d.work / trail.FILE)


# --- the gate ---------------------------------------------------------------------------------------------------------


def test_nothing_is_merged_before_the_manager_said_yes(office: Desk) -> None:
    run = office.planned(c5="Las Vegas")
    assert office.go("--apply", run, answers=("Ana Ruiz", "MERGE 2 AND CHANGE 1")) == 1
    assert office.said("your manager has not been asked about this yet") and office.fake.writes() == 0
    with opened(office) as d:
        r, page = d.ask(run, "Ray Pike")
        assert (r.manager, len(r.items)) == ("Ana Ruiz", 2) and page == d.run_folder(run) / api.REQUEST
        assert manager.shown(page.read_text())["fixes"] == [["Cobalt Foods", "city", " Las  Vegas", "Las Vegas"]]
        with pytest.raises(wb.WritebackError, match="Ana Ruiz has not answered yet"):
            d.confirmation(run)
        for name, phrase in (("Ana Ruiz", "MERGE 2 AND CHANGE 1"), ("Ray Pike", "TRY 1")):
            with pytest.raises(wb.WritebackError, match="Ana Ruiz has not answered yet"):
                d.apply(run, name=name, phrase=phrase, digest="", user="x")
        with manager.quick():
            _, page = d.ask(run, "Ray Pike")
        assert d.hear(run, manager.answer(page.read_text(), back="Not Birch")).status == "returned"
        with pytest.raises(wb.WritebackError, match="Ana Ruiz sent this back"):
            d.confirmation(run)
    assert office.fake.writes() == 0
    office.yes(run)
    assert office.go("--apply", run, answers=("Ray Pike", "MERGE 2 AND CHANGE 1")) == 0 and office.said("2 merged")


def test_a_yes_to_one_plan_is_no_yes_to_the_next(office: Desk) -> None:
    one = office.planned()
    office.yes(one)
    two = office.planned()
    assert office.go("--apply", two, answers=CONFIRM) == 1 and office.said("has not been asked about this yet")
    assert office.fake.writes() == 0


@pytest.mark.parametrize(("spoil", "why"), [
    ("UPDATE crm_writes SET after = 'Elko'", "this is not what Ana Ruiz approved"),
    ("UPDATE crm_cleanups SET files = replace(files, 'before.json\": \"', 'before.json\": \"0')", "changed after it was saved"),
    ("UPDATE reviews SET seal = 'x'", "this is not what Ana Ruiz approved"),
    ("DELETE FROM reviews", "has not been asked about this yet")])  # fmt: skip
def test_a_plan_changed_under_the_yes_is_not_sent(office: Desk, spoil: str, why: str) -> None:
    run = office.planned(c5="Las Vegas")
    office.yes(run)
    with office.conn() as conn:
        conn.execute(spoil)
    assert office.go("--apply", run, answers=("Ana Ruiz", "MERGE 2 AND CHANGE 1")) == 1 and office.said(why), office.lines
    assert office.fake.writes() == 0


def test_other_merges_under_the_same_run_are_not_sent(office: Desk) -> None:
    run = office.planned()
    office.yes(run)
    with opened(office) as d:
        _, data = cleanup.load(d.run_folder(run))
        _rewrite(d, run, [m | {"why": "the same one, honestly"} for m in data["merges"]])
        with pytest.raises(wb.WritebackError, match="this is not what Ana Ruiz approved"):
            d.confirmation(run)


def test_a_changed_before_file_can_be_neither_asked_about_nor_answered(office: Desk) -> None:
    run = office.planned()
    with opened(office) as d, manager.quick():
        _, page = d.ask(run, "Ray Pike")
        said = manager.answer(page.read_text(), skip=(0,))
        path = d.run_folder(run) / cleanup.BEFORE
        path.write_text(path.read_text() + " ")
        with pytest.raises(wb.WritebackError, match="changed after it was saved"):
            d.hear(run, said)
        with pytest.raises(wb.WritebackError, match="changed after it was saved"):
            d.ask(run, "Ray Pike")
        asked = d.asked_about(run)
        assert asked and asked.status == "asked"  # the answer and its skips are kept together, or neither is


def test_one_yes_covers_a_trial_and_the_rest(office: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "TRY", 1)
    run = office.planned()
    office.yes(run)
    assert office.go("--apply", run, answers=("Ray Pike", "TRY 1")) == 0 and len(office.fake.gone) == 2
    assert office.go("--apply", run, answers=("Ray Pike", "MERGE 1")) == 0, office.lines
    assert office.fake.merges == 2


def test_a_plan_lasts_a_week_and_then_needs_a_new_yes(office: Desk) -> None:
    run = office.planned()
    office.yes(run)
    with office.conn() as conn:
        conn.execute("UPDATE crm_write_runs SET made_at = strftime('%Y-%m-%dT%H:%M:%SZ', made_at, '-6 days')")
    with opened(office) as d:
        assert d.confirmation(run).phrase == "MERGE 2"
        d.conn.execute("UPDATE crm_write_runs SET made_at = strftime('%Y-%m-%dT%H:%M:%SZ', made_at, '-2 days')")
        with pytest.raises(wb.WritebackError, match="older than 7 days"):
            d.confirmation(run)
        d.conn.rollback()


# --- what the manager skips --------------------------------------------------------------------------------------------


def test_a_skipped_merge_is_left_out_everywhere_and_asked_again_next_month(office: Desk) -> None:
    run = office.planned()
    with opened(office) as d:
        assert {x["from_record_id"] for x in d.after(run)} >= {"2", "4"}
        manager.approves(d, run, skip=(1,))
        c = d.confirmation(run)
        assert c.phrase == "MERGE 1" and len(c.merges) == 1 and "Alder" in c.merges[0]
        assert "Ana Ruiz approved this on" in c.warning[1] and "skipped 1 merge(s)" in c.warning[1]
        assert not any("goes on with a cleanup that stopped" in w for w in c.warning)
        assert "4" not in {x["from_record_id"] for x in d.after(run)}
    assert "4" not in {x["from_record_id"] for x in office.rows(office.run_dir(run) / cleanup.AFTER_CSV)}
    assert office.go("--apply", run, answers=("Ray Pike", "MERGE 1")) == 0, office.lines
    assert set(office.fake.gone) == {"1", "2"} and "4" in office.fake.records["companies"]
    (skipped,) = [r for r in office.rows(office.run_dir(run) / cleanup.RESULT_CSV) if r["merged_record_id"] == "4"]
    assert skipped["detail"] == "skipped by Ana Ruiz"
    (office.out / "crm" / "hubspot" / "warehouse.db").unlink()
    seed(office.out, "hubspot", office.fake.records["companies"])
    assert office.go("--list") == 0
    (again,) = [r for r in office.rows(office.work / worklist.MERGES) if r["merge_record_id"] == "hubspot:4"]
    assert again["decision"] == ""  # a skip is not a no


def test_merges_marked_in_a_request_that_is_sent_back_stay_in_it(office: Desk) -> None:
    run = office.planned()
    with opened(office) as d, manager.quick():
        _, page = d.ask(run, "Ray Pike")
        d.hear(run, manager.answer(page.read_text(), skip=(0,), back="Look again"))
        r, _ = d.ask(run, "Ray Pike")
        assert len(r.items) == 2


def test_with_every_merge_skipped_only_the_corrections_are_left(office: Desk) -> None:
    run = office.planned(c5="Las Vegas")
    with opened(office) as d:
        manager.approves(d, run, skip=(0, 1))
        assert d.confirmation(run).phrase == "CHANGE 1"
    run = office.planned()
    with opened(office) as d:
        manager.approves(d, run, skip=(0, 1))
        with pytest.raises(wb.WritebackError, match="nothing to change"):
            d.confirmation(run)


def test_a_merge_that_was_to_go_with_a_skipped_one_is_skipped_too(hs: Office[Any]) -> None:  # noqa: F811
    """One person three times: the yes to 2 into 1 is skipped, so 3, whose yes was to go into 2, stays as well."""
    hs.w.recs["opportunities"] = {}
    hs.w.recs["contacts"]["3"] = person(phone="212-555-0102")
    hs.w.tie(("contacts", "3"), ("accounts", "1"), "Primary")
    found = hs.listed()
    with hs.open() as d:
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
        data = [asdict(p) for p in plan.pairs]
        assert len(data) == 2
        data[1]["via"] = data[0]["merge"]  # as a plan has it when the yeses are 3 into 2 and 2 into 1
        _rewrite(d, plan.run_id, data)
        manager.approves(d, plan.run_id, skip=(0,))
        rows = cleanup.merges(d.conn, "acme", plan.run_id)
        assert [m["status"] for m in rows] == ["blocked", "blocked"]
        assert rows[0]["detail"] == "skipped by Ana Ruiz"
        assert rows[1]["detail"] == f"skipped by Ana Ruiz: it was to go with record {rows[0]['merge_id']}"


def test_each_group_of_duplicates_has_one_number_on_every_screen(office: Desk) -> None:
    """Records 1, 2 and 3 are one company, 4 and 5 another, 6 and 7 a third, and a contact has a company's number."""
    run = office.planned()
    with opened(office) as d, manager.quick():
        real = json.loads((d.run_folder(run) / cleanup.BEFORE).read_text())["merges"]
        pairs = [cleanup.Pair(a, b) for a, b in ("12", "45", "67", "13")] + [cleanup.Pair("1", "2", object="contacts")]
        data = {"merges": [asdict(p) for p in pairs]}
        assert api._groups(data, pairs) == [1, 2, 3, 1, 4]
        assert api._groups(data, [pairs[2], pairs[3]]) == [3, 1]  # and it keeps it when others are skipped or made
        _, page = d.ask(run, "Ray Pike")
        assert [x["group"] for x in manager.shown(page.read_text())["items"]] == [1, 2] and len(real) == 2
        d.hear(run, manager.answer(page.read_text(), skip=(0,)))
        assert d.confirmation(run).groups == [2]


def test_one_group_s_merges_are_shown_together(hs: Office[Any]) -> None:  # noqa: F811
    hs.w.recs["contacts"]["3"] = person(phone="212-555-0102")
    hs.w.tie(("contacts", "3"), ("accounts", "1"), "Primary")
    found = hs.listed()
    with hs.open() as d, manager.quick():
        d.answer({p.id: worklist.Answer("yes") for p in found.values()})
        plan = d.plan()
        data = [asdict(p) for p in plan.pairs]
        people = [m for m in data if m["object"] == "contacts"]
        others = [m for m in data if m["object"] != "contacts"]
        assert len(people) == 2 and others
        _rewrite(d, plan.run_id, [people[0], *others, people[1]])
        r, page = d.ask(plan.run_id, "Ray Pike")
        items = manager.shown(page.read_text())["items"]
        assert [x["group"] for x in items] == [1, 1, *range(2, 2 + len(others))]
        assert [i[1] for i in r.items[:2]] == [m["merge"] for m in people]
        d.hear(plan.run_id, manager.answer(page.read_text(), skip=(1,)))  # the answer is about what was shown there
        assert {m["merge_id"]: m["status"] for m in cleanup.merges(d.conn, "acme", plan.run_id)
                if m["object"] == "contacts"} == {people[0]["merge"]: "planned", people[1]["merge"]: "blocked"}  # fmt: skip


def _rewrite(d: api.Desk, run: str, merges: list[dict[str, Any]]) -> None:
    """A before file with other merges in it, saved as the plan would have."""
    path = d.run_folder(run) / cleanup.BEFORE
    path.write_text(json.dumps(json.loads(path.read_text()) | {"merges": merges}))
    files = cleanup.saved_files(d.conn, "acme", run) | {cleanup.BEFORE: sha256_file(path)}
    with d.conn:
        d.conn.execute("UPDATE crm_cleanups SET files = ? WHERE run_id = ?", (json.dumps(files, sort_keys=True), run))


# --- the command line --------------------------------------------------------------------------------------------------


def test_the_command_line_asks_takes_the_answer_and_says_what_is_next(office: Desk, tmp_path: Path) -> None:
    run, reply = office.planned(), tmp_path / "answer.txt"
    assert office.said("ask your manager: make crm-cleanup TENANT=acme CRM=hubspot") and office.said(f"--ask {run} --by")
    assert office.go("--ask", run) == 1 and office.said("type your full name")
    with manager.quick():
        assert office.go("--ask", run, "--by", "Ray Pike") == 0, office.lines
    page = office.run_dir(run) / api.REQUEST
    assert office.said("2 merge(s) wait for Ana Ruiz") and office.said(str(page)) and office.said(f"--answer {run} --file")
    assert office.go("--answer", run) == 1 and office.said("which text file")
    assert office.go("--answer", run, "--file", str(reply)) == 1 and office.said("can't be read (FileNotFoundError)")
    reply.write_bytes(b"\xff\xfe ok!")
    assert office.go("--answer", run, "--file", str(reply)) == 1 and office.said("no answer in that")
    reply.write_text(manager.answer(page.read_text(), back="Birch is two firms"))
    assert office.go("--answer", run, "--file", str(reply)) == 0
    assert office.said("Ana Ruiz sent it back: Birch is two firms") and office.said("--plan")
    with manager.quick():
        assert office.go("--ask", run, "--by", "Ray Pike") == 0
    reply.write_text(manager.answer(page.read_text(), skip=(1,)))
    assert office.go("--answer", run, "--file", str(reply)) == 0
    assert office.said("Ana Ruiz approved 1 merge(s) and skipped 1") and office.said(f"within 7 days of the plan: make crm-cleanup TENANT=acme CRM=hubspot ARGS='--apply {run}'")
    assert office.go("--apply", run, answers=("Ray Pike", "MERGE 1")) == 0 and office.said("Step 1 of 2. Ana Ruiz approved this.")


def test_a_lost_passcode_is_cleared_from_the_command_line(office: Desk) -> None:
    run = office.planned()
    office.yes(run)
    assert office.go("--forget-passcode") == 0 and office.said("Ana Ruiz has no passcode now")
    with office.conn() as conn:
        assert [r[0] for r in conn.execute("SELECT key FROM review_managers")] == [None]
    with opened(office) as d:
        assert d.confirmation(run).phrase == "MERGE 2"  # what was approved stays approved
    said = [(r["manager"], r["manager_said"]) for r in trails(office) if not r["run"]]
    assert said == [("Ana Ruiz", "passcode cleared"), ("Ana Ruiz", "passcode set")]


@pytest.mark.parametrize("args", [("--ask", "r"), ("--answer", "r"), ("--approvals",), ("--forget-passcode",)])
def test_cleaning_files_asks_no_manager(office: Desk, args: tuple[str, ...]) -> None:
    assert office.go(*args, crm="csv") == 1 and office.said("a manager approves what changes a CRM")


def test_without_a_named_manager_there_is_nobody_to_ask(office: Desk) -> None:
    run = office.planned()
    with office.conn() as conn:
        conn.execute("UPDATE integrations SET settings = replace(settings, 'Ana Ruiz', '')")
    assert office.go("--ask", run, "--by", "Ray Pike") == 1 and office.fake.writes() == 0
    assert office.go("--forget-passcode") == 1 and office.said("name who may approve a cleanup first")


# --- the trail ---------------------------------------------------------------------------------------------------------


def test_the_trail_says_who_asked_who_approved_who_started_it_and_what_came_of_it(office: Desk) -> None:
    run = office.planned(c5="Las Vegas")
    assert trails(office) == []  # a plan nobody was asked about is no event
    with opened(office) as d, manager.quick():
        d.ask(run, "Ray Pike")
        _, page = d.ask(run, "Ray Pike")
        d.hear(run, manager.answer(page.read_text(), back="=Not now"))
        _, page = d.ask(run, "Lee Moss")
        d.hear(run, manager.answer(page.read_text(), skip=(1,)))
    assert office.go("--apply", run, answers=("Ray Pike", "MERGE 1 AND CHANGE 1")) == 0, office.lines
    rows = [r for r in trails(office) if r["run"]]
    assert [(r["manager_said"], r["change"], r["asked_by"]) for r in rows] == [
        ("asked again", "request", "Ray Pike"), ("sent back", "request", "Ray Pike"),
        ("approved", "correct", "Lee Moss"), ("approved", "merge", "Lee Moss"), ("skipped", "merge", "Lee Moss")]  # fmt: skip
    assert rows[1]["note"] == "'=Not now"  # no formula for the spreadsheet to run
    fix, merge, skipped = rows[2:]
    assert (fix["name"], fix["field"], fix["before"], fix["after"], fix["outcome"]) == ("Cobalt Foods", "city", " Las  Vegas", "Las Vegas", "changed")
    assert (merge["merged_away_id"], merge["record_id"], merge["outcome"]) == ("2", "1", "merged") and "ALDER" in merge["name"]
    assert merge["started_by"].startswith("Ray Pike (") and merge["started_on"] and merge["answered_on"] and merge["outcome_on"]
    assert (skipped["merged_away_id"], skipped["started_by"]) == ("4", "") and skipped["note"] == "skipped by Ana Ruiz"
    assert {r["manager"] for r in rows} == {"Ana Ruiz"} and tuple(rows[0]) == trail.HEADER


def test_the_trail_leaves_out_what_the_manager_never_saw_and_outlives_its_folder(office: Desk) -> None:
    office.fake.links["2"]["companies"] = ["1"]  # a parent and child: blocked by the plan itself
    run = office.planned()
    office.yes(run)
    assert office.go("--apply", run, answers=("Ray Pike", "MERGE 1")) == 0, office.lines
    (row,) = [r for r in trails(office) if r["run"]]
    assert row["merged_away_id"] == "4" and "Birch" in row["name"]
    (office.run_dir(run) / cleanup.BEFORE).unlink()
    (row,) = [r for r in trails(office) if r["run"]]
    assert row["merged_away_id"] == "4" and row["manager_said"] == "approved"


def test_a_cleanup_from_before_approvals_says_nobody_was_asked(office: Desk) -> None:
    run = office.planned()
    office.yes(run)
    assert office.go("--apply", run, answers=("Ray Pike", "MERGE 2")) == 0
    with office.conn() as conn:
        conn.execute("DELETE FROM reviews")
    assert {r["manager_said"] for r in trails(office) if r["run"]} == {trail.NOBODY}


def test_the_request_is_one_file_of_the_business_s_own(office: Desk) -> None:
    run = office.planned()
    with opened(office) as d, manager.quick():
        _, page = d.ask(run, "Ray Pike")
    assert page.parent.parent.parent.stat().st_mode & 0o077 == 0 and not page.with_suffix(".new").exists()
    shown = manager.shown(page.read_text())
    assert (shown["business"], shown["where"], shown["asked_by"]) == ("acme", "HubSpot account 4242", "Ray Pike")
    assert "id 2" in shown["items"][0]["goes"] and "id 1" in shown["items"][0]["stays"]
    assert ["city", "Sparks", "Reno"] in shown["items"][0]["lost"]
