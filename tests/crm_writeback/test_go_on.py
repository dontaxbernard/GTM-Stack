"""Going on with a cleanup after a trial, a stop or a wait: what a person said or changed in between counts, a trial
takes merges in the order of the whole run, and what the screen offers next is something that works."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gtm_stack import connections as ig
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import Request, Response
from gtm_stack.crm_writeback import cleanup, worklist
from gtm_stack.crm_writeback import desk as api
from gtm_stack.quality import review_lists
from tests.cli.test_page_clean import _many
from tests.crm_writeback.manager import confirmed
from tests.crm_writeback.people_world import Force, Hub, sf
from tests.crm_writeback.stress import LATER
from tests.crm_writeback.test_cleanup import SETTINGS, Desk, cut_off, only, seed
from tests.crm_writeback.test_people import FIRM, Office, deal, human, person
from tests.crm_writeback.test_whole_list import ALL, _merges, answers, approve, merges, pairs

GROUP = {"c1": ("Acme Inc", "acme.example"), "c2": ("Acme, Inc.", "acme.test"), "c3": ("Acme Europe", "acme.test")}


def firms(n: int = 10) -> dict[str, tuple[str, str]]:
    return {f"c9{i + 1000 * k}": (f"Firm {i}", f"firm{i}.example") for i in range(1, n + 1) for k in (0, 1)}


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    d = Desk(tmp_path)
    d.on(ALL)
    seed(d.out, "hubspot", d.fake.records["companies"], ("51",))
    yield d


def aged(desk: Desk, run: str, hours: float) -> None:
    made = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with desk.conn() as conn:
        conn.execute("UPDATE crm_write_runs SET made_at = ? WHERE run_id = ?", (made, run))


# --- what a person said since -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("new_ids", [False, True])
@pytest.mark.parametrize("said", ["no", "not sure"])
def test_a_no_after_the_trial_counts_in_a_group_too(desk: Desk, new_ids: bool, said: str) -> None:
    """3 goes into 2, which the trial has put into 1: the no names the ids of before."""
    only(desk, **firms(), **GROUP)
    desk.fake.new_ids = new_ids
    run = desk.planned()
    assert desk.go("--apply", run, answers=approve("TRY 11")) == 0 and "3" not in merges(desk)
    desk.edit(worklist.MERGES, lambda r: r.update(decision=said) if r["merge_name"] == "Acme Europe" else None)
    assert desk.go("--apply", run, answers=approve(1)) == 1 and desk.said("was answered no after it was made")
    assert "3" not in merges(desk)


def _yes(desk: Desk, todo: list[tuple[str, str]], **rows: str) -> None:
    """Whether a plan of these (into, from) still has its yes. rows: a_b="no" says no to the pair of a and b."""
    asked = [worklist.Proposal(k, "merge", "company", f"hubspot:{k.split('_')[0][1:]}", "", "", v,
                               f"hubspot:{k.split('_')[1]}", "", "", {}) for k, v in rows.items()]  # fmt: skip
    with (api.opened("acme", "hubspot", db=desk.db, out=desk.out, env={"GTM_ACME_HUBSPOT_WRITE": "x"},
                     transport=desk.fake) as d, pytest.MonkeyPatch.context() as patch):  # fmt: skip
        patch.setattr(worklist, "proposals", lambda folder: asked)
        d._still_yes([("accounts", a, b) for a, b in todo])


def test_a_no_between_two_that_would_be_one_through_a_third_counts(desk: Desk) -> None:
    desk.planned()
    with pytest.raises(wb.WritebackError, match="answered no after"):
        _yes(desk, [("1", "2"), ("1", "3")], c2_3="no")
    with pytest.raises(wb.WritebackError, match="keeps the other record"):
        _yes(desk, [("1", "2")], c2_1="yes")
    _yes(desk, [("1", "2"), ("1", "3")], c1_2="yes", c2_4="no", c3_5="no", c4_5="not sure")
    _yes(desk, [("1", "1"), ("1", "3")], c1_4="no")  # 2 went into 1 in another cleanup since


@pytest.mark.parametrize("name", [worklist.MERGES, worklist.FIXES])
def test_a_spoiled_kind_of_record_is_refused_in_plain_words(desk: Desk, name: str) -> None:
    run = desk.planned()
    desk.yes(run)
    desk.edit(name, lambda r: r.update(record="Company "))
    assert desk.go("--apply", run, answers=approve(1)) == 1 and desk.fake.merges == 0
    assert desk.said(f"{name} row 2: its record column must say company")


# --- what a person changed since --------------------------------------------------------------------------------------


@pytest.mark.parametrize("change", [{"name": "Zenith Bakery"}, {"phone": "415-555-0142"}])
def test_a_check_does_not_take_an_edit_for_what_the_merge_left(desk: Desk, change: dict[str, str]) -> None:
    """Cut off after 2 went into 1, then someone makes 1 another company, or fills an empty field: 3 stays out."""
    only(desk, **GROUP)
    desk.fake.new_ids = False
    run = desk.planned()
    cut_off(desk, run, approve(2))
    desk.fake.records["companies"]["1"] |= change
    desk.go("--check", run)
    assert desk.go("--apply", run, answers=approve(1)) == 0, desk.lines
    assert [m["status"] for m in _merges(desk, run)] == ["merged", "skipped_changed"] and merges(desk) == ["2"]


def test_a_check_of_a_merge_nobody_touched_lets_its_group_go_on(desk: Desk) -> None:
    only(desk, **GROUP)
    run = desk.planned()
    cut_off(desk, run, approve(2))
    assert desk.go("--check", run) == 1 and desk.said("To go on with the other 1")
    assert desk.go("--apply", run, answers=approve(1)) == 0 and merges(desk) == ["2", "3"]


@pytest.mark.parametrize(("city", "status"), [("Napa, ask Bo", "skipped_changed"), ("Ely", "merged")])
def test_an_edit_to_a_field_this_run_corrected_counts(desk: Desk, city: str, status: str) -> None:
    only(desk, **firms(12))
    desk.fake.new_ids = False
    kept = desk.fake.records["companies"]["91012"]
    kept["city"] = " Las  Vegas"
    run = desk.planned(c91012="Ely")
    assert desk.go("--apply", run, answers=approve("TRY 2 AND CHANGE 1")) == 0, desk.lines
    assert kept["city"] == "Ely" and "12" not in merges(desk)
    kept["city"] = city
    assert desk.go("--apply", run, answers=approve(10)) == 0, desk.lines
    assert {m["keep_id"]: m["status"] for m in _merges(desk, run)}["91012"] == status


def test_a_day_written_to_a_field_with_a_time_is_no_edit(desk: Desk) -> None:
    f = {"renews": ("2026-12-31", wb.Field("renews", "date", True))}
    held = [("2026-12-31T00:00:00Z", {"renews"}), ("2026-12-31", {"renews"}), ("2026-12-31T09:30:00Z", set()), ("", set())]
    m = cleanup._Merging.__new__(cleanup._Merging)
    m.ours, m.sights = {("accounts", "1"): f}, {"accounts": SimpleNamespace(editable={"renews": True})}  # type: ignore[dict-item]
    for value, ours in held:
        assert m.still_ours("accounts", "1", cleanup.Snapshot({"renews": value} if value else {}, {})) == ours


# --- what a trial takes ------------------------------------------------------------------------------------------------


def test_a_trial_keeps_the_order_inside_a_group(tmp_path: Path) -> None:
    """11 waits for its company, so 12 and 13, which come after it in the same group, wait too."""
    w = Hub()
    w.recs["accounts"] = {"1": {"name": "Alder", "domain": "a.example"}, "2": {"name": "ALDER", "domain": "a.example"},
                          "3": {"name": "Birch", "domain": "b.example"}}  # fmt: skip
    ids = ["10", "11", "12", "13", *(str(100 * k + j) for k in range(1, 12) for j in (1, 2))]
    for i in ids:
        w.recs["contacts"][i] = person(at="3") if len(i) == 2 else person(f"P{int(i) // 100}", "Oh", f"p{i[:-1]}@a.example", "3")  # fmt: skip
        w.tie(("contacts", i), ("accounts", "3"), "Primary")
    w.recs["contacts"]["10"] |= {"jobtitle": "COO", "phone": "212-555-0101"}
    w.tie(("contacts", "11"), ("accounts", "2"))
    office = Office(w, tmp_path)
    run = office.plan().run_id
    for typed in ("TRY 10", ""):
        with office.open() as d:
            shown = confirmed(d, run)
            done = d.apply(run, name=shown.approver, phrase=typed or shown.phrase, digest=shown.digest, user="t")
            now = cleanup.now_ids(d.conn, "acme", "hubspot")
        assert all(now("contacts", i) == w.now("contacts", i) for i in ids), typed
        assert not typed or not {"11", "12", "13"} & {m["gone"] for m in w.merged}
    assert done.status == "applied" and done.merges["merged"] == len(w.merged) == 15


def three_of_one(crm: str, tmp: Path) -> tuple[Office[Any], str, list[str]]:
    """Ana three times: the first two share an address, and the last two a phone number. With 1 and 2 on the list, 3 is
    asked about by her name and company alone, and the merge of 2 brings 1 the number that 3 has."""
    w: Any = Hub() if crm == "hubspot" else Force()
    ids = ["1", "2", "3"] if crm == "hubspot" else [sf("contacts", i) for i in (1, 2, 3)]
    number = "212-555-0101"
    if crm == "hubspot":
        w.recs["accounts"] = {"1": {"name": "Alder", "domain": "a.example"}}
        w.recs["contacts"] = dict(zip(ids, (person(jobtitle="COO"), person(phone=number), person(mail="", phone=number)), strict=True))
        for i in ids:
            w.tie(("contacts", i), ("accounts", "1"), "Primary")
    else:
        w.recs["accounts"] = {FIRM: {"Name": "Alder"}}
        w.recs["contacts"] = dict(zip(ids, (human(Title="COO"), human(Phone=number), human(mail="", Phone=number)), strict=True))
    w.recs["contacts"][ids[0]] |= {"how_to_reach": "by email"} if crm == "hubspot" else {"Description": "met at expo"}
    office = Office(w, tmp)
    plan = office.plan()
    assert [(p.keep, p.merge) for p in plan.pairs] == [(ids[0], ids[1]), (ids[0], ids[2])]
    assert "same name at one company" in plan.pairs[1].why
    return office, plan.run_id, ids


def go(office: Office[Any], run: str, between: Callable[[], None]) -> cleanup.Outcome:
    """The run on one yes, with something that happens just before its second merge."""
    with office.open() as d:
        shown = confirmed(d, run)
        return d.apply(run, name=shown.approver, phrase=shown.phrase, digest=shown.digest, user="t",
                       tell=lambda n, of: between() if (n, of) == (2, 2) else None)  # fmt: skip


@pytest.mark.parametrize("crm", ["hubspot", "salesforce"])
@pytest.mark.parametrize("stopped", [False, True])
def test_what_our_own_merge_filled_in_is_no_change_to_the_next_one(tmp_path: Path, crm: str, stopped: bool) -> None:
    office, run, _ = three_of_one(crm, tmp_path)

    def stop() -> None:
        raise KeyboardInterrupt

    if stopped:
        with pytest.raises(KeyboardInterrupt):
            go(office, run, stop)
        with office.open() as d:
            assert d.check(run, now=LATER).merges["planned"] == 1
        assert len(office.w.recs["contacts"]) == 2
    done = go(office, run, lambda: None)
    assert done.status == "applied" and done.merges["merged"] == 2, done
    assert len(office.w.recs["contacts"]) == 1


@pytest.mark.parametrize("crm", ["hubspot", "salesforce"])
@pytest.mark.parametrize("who", [0, 2])
def test_what_a_person_changed_between_two_merges_of_a_group_still_counts(tmp_path: Path, crm: str, who: int) -> None:
    office, run, ids = three_of_one(crm, tmp_path)
    people = office.w.recs["contacts"]

    def edit() -> None:
        people[office.w.now("contacts", ids[who])]["phone" if crm == "hubspot" else "Phone"] = "415-555-0102"

    done = go(office, run, edit)
    assert done.merges["merged"] == 1 and done.merges["skipped_changed"] == 1 and len(people) == 2


def test_people_and_deals_that_name_each_other_can_be_tried(tmp_path: Path) -> None:
    w = Hub()
    w.recs["accounts"] = {"1": {"name": "Alder", "domain": "a.example"}}
    for k in range(1, 13):
        for i in (10 * k + 1, 10 * k + 2):
            who, what = ("contacts", str(i)), ("opportunities", f"7{i}")
            w.recs["contacts"][who[1]] = person(f"Ana{k}", f"Ruiz{k}", f"p{k}@a.example")
            w.recs["opportunities"][what[1]] = deal(f"Renewal {k}")
            for a, b in ((who, ("accounts", "1")), (what, ("accounts", "1")), (what, who)):
                w.tie(a, b)
    office = Office(w, tmp_path)
    run = office.plan().run_id
    for made in (10, 20):
        with office.open() as d:
            shown = confirmed(d, run)
            done = d.apply(run, name=shown.approver, phrase=shown.trial, digest=shown.digest, user="t")
        assert done.status == "tried" and len(w.merged) == made


def test_a_second_trial_goes_on_inside_the_groups(desk: Desk) -> None:
    only(desk, **{f"c{k}{i[1:]}": (name.replace("Acme", f"Acme{k}"), site.replace("acme", f"acme{k}"))
                  for k in range(1, 13) for i, (name, site) in GROUP.items()})  # fmt: skip
    run = desk.planned()
    for n in (10, 20):
        assert desk.go("--apply", run, answers=approve("TRY 10")) == 0 and desk.fake.merges == n
    assert desk.said("do the other 4")


def test_a_trial_that_could_merge_nothing_says_so(desk: Desk, tmp_path: Path) -> None:
    run = pairs(desk, 12)
    for m in _merges(desk, run)[:2]:
        desk.fake.records["companies"][m["merge_id"]]["city"] = "changed since"
    assert desk.go("--apply", run, answers=approve("TRY 2")) == 0
    assert desk.said("None of the merges you tried could be made") and not desk.said("The trial is done")
    (tmp_path / "page").mkdir()
    biz = _many(tmp_path / "page", 12)
    biz.p.see("/confirm")
    for i in range(1, 13):
        biz.fake.records["companies"][str(1000 + i)]["city"] = "changed since"
    biz.p.press(biz.sure().form("/clean"), phrase="TRY 2")
    assert "None of the merges you tried could be made" in biz.p.wait().text


# --- what it offers next ------------------------------------------------------------------------------------------------


def _with_a_correction(desk: Desk) -> str:
    only(desk, **firms(12), c5000=("Zed", "zed.example"))
    desk.fake.records["companies"]["5000"]["city"] = " Las  Vegas"
    return desk.planned(c5000="Ely")


@pytest.mark.parametrize("landed", [True, False])
def test_cut_off_in_the_corrections_it_goes_on_only_when_all_were_written(desk: Desk, landed: bool,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    run, real = _with_a_correction(desk), desk.fake.send

    def die(request: Request, timeout: float) -> Response:
        if "/batch/update" in request.url:
            if landed:
                real(request, timeout)
            raise KeyboardInterrupt
        return real(request, timeout)

    desk.fake.send = die  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=approve("MERGE 12 AND CHANGE 1")) == 1
    desk.fake.send = real  # type: ignore[method-assign]
    monkeypatch.setattr(wb, "SETTLE_MINUTES", 0)
    desk.go("--check", run)
    assert desk.said("To go on with the other 12") == landed and desk.said("This cleanup can't go on") != landed
    assert desk.go("--apply", run, answers=approve(12)) == (0 if landed else 1)
    assert desk.fake.merges == (12 if landed else 0)


@pytest.mark.parametrize("away", [2, 1000])
def test_a_crm_that_is_away_does_not_use_up_the_yes(desk: Desk, away: int) -> None:
    """Planned 23 hours ago, and the CRM is away for hours once the yes is given."""
    run, real, away = pairs(desk, 12), desk.fake.send, away * 3600
    aged(desk, run, 23)

    def send(request: Request, timeout: float) -> Response:
        aged(desk, run, 23 + sum(desk.waited) / 3600)
        return Response(503, {}, b"{}") if sum(desk.waited) < away else real(request, timeout)

    desk.fake.send = send  # type: ignore[method-assign]
    code = desk.go("--apply", run, answers=approve(12))
    if code:
        assert desk.said("the CRM could not be read (HTTP 503)") and desk.said("To go on with the other 12")
        away = 0
        code = desk.go("--apply", run, answers=approve(12))
    assert code == 0 and desk.fake.merges == 12, desk.lines


def test_a_plan_nobody_started_still_ends_after_a_week(desk: Desk) -> None:
    run = pairs(desk, 12)
    with desk.conn() as conn:
        assert api.rest(conn, "acme", "hubspot", run) == 0  # there is nothing to go on with before the first yes
    aged(desk, run, 7 * 24 + 1)
    assert desk.go("--apply", run, answers=approve(12)) == 1 and desk.said("older than 7 days")


def test_a_plan_that_waited_a_day_for_calls_is_a_new_plan(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return dt.datetime.now(tz) + dt.timedelta(seconds=sum(desk.waited))

    monkeypatch.setattr(cleanup, "datetime", Clock)
    monkeypatch.setattr(wb, "datetime", Clock)
    real = desk.fake.send

    def send(request: Request, timeout: float) -> Response:
        got = real(request, timeout)
        left = "50" if sum(desk.waited) < 25 * 3600 else "1000"
        return Response(got.status, {"X-HubSpot-RateLimit-Daily": "1000", "X-HubSpot-RateLimit-Daily-Remaining": left},
                        got.body)  # fmt: skip

    pairs(desk, 12)
    desk.fake.send = send  # type: ignore[method-assign]
    assert desk.go("--plan") == 0 and sum(desk.waited) >= 25 * 3600
    with desk.conn() as conn:
        run = conn.execute("SELECT max(run_id) FROM crm_write_runs").fetchone()[0]
    assert desk.go("--apply", run, answers=approve(12)) == 0 and desk.fake.merges == 12


def test_a_stop_at_the_first_reads_tells_the_true_totals(desk: Desk) -> None:
    run, real = pairs(desk, 12), desk.fake.send
    assert desk.go("--apply", run, answers=approve("TRY 10")) == 0
    desk.fake.send = lambda request, timeout: Response(401, {}, b"{}")  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=approve(2)) == 1
    assert desk.said("0 corrected, 10 merged, 0 skipped (changed since approval), 0 failed, 2 not reached")
    assert desk.said("To go on with the other 2")
    desk.fake.send = real  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=approve(2)) == 0 and desk.fake.merges == 12


def test_a_key_that_stops_working_in_a_wait_stops_the_run_whole(desk: Desk) -> None:
    run, real = pairs(desk, 3), desk.fake.send

    def send(request: Request, timeout: float) -> Response:
        if desk.waited:
            return Response(401, {}, b"{}")
        left = "50" if desk.fake.merges else "1000"
        got = real(request, timeout)
        return Response(got.status, {"X-HubSpot-RateLimit-Daily": "1000", "X-HubSpot-RateLimit-Daily-Remaining": left},
                        got.body)  # fmt: skip

    desk.fake.send = send  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=approve(3)) == 1 and desk.said("the CRM could not be read (HTTP 401)")
    assert desk.said("1 merged") and desk.said("To go on with the other 2")


@pytest.mark.parametrize("why", ["old", "settings"])
def test_the_page_offers_to_go_on_only_while_it_can(tmp_path: Path, why: str) -> None:
    biz = _many(tmp_path, 12)
    biz.p.see("/confirm")
    biz.p.press(biz.sure().form("/clean"), phrase="TRY 10")
    assert "Go on with the other 2" in biz.p.wait().text
    last = biz.work.last("hubspot")
    assert last is not None and last.rest == 2
    if why == "old":
        aged(biz.desk, last.run_id, 8 * 24)
    else:
        biz.desk.on({**SETTINGS, "max_merges": "all", "max_records": "7"})
    home = biz.p.see()
    assert "Go on with" not in home.text and "Read HubSpot again" in home.text
    with biz.desk.conn() as conn:
        ig.disconnect(conn, "acme", "hubspot-write")
    assert "Go on with" not in biz.p.see().text  # nor does the page fall over


def test_a_mind_changed_after_the_trial_has_a_way_out_on_the_page(tmp_path: Path) -> None:
    biz = _many(tmp_path, 12)
    biz.p.see("/confirm")
    biz.p.press(biz.sure().form("/clean"), phrase="TRY 10")
    seen = biz.p.wait()
    assert "Go on with the other 2" in seen.text and "Read HubSpot again" in seen.text


def test_going_on_asks_for_both_screens_again(tmp_path: Path) -> None:
    biz = _many(tmp_path, 12)
    biz.p.see("/confirm")
    biz.p.press(biz.sure().form("/clean"), phrase="TRY 10")
    go_on = biz.p.wait().form("/go-on")
    biz.p.press(go_on)
    last = biz.sure().form("/clean")
    biz.p.press(go_on)
    assert biz.p.press(last, phrase="MERGE 2").status == 409 and biz.fake.merges == 10


def test_a_field_added_to_the_crm_since_ends_the_run_and_says_so(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    """The saved files don't have it, so only a new plan helps: going on is not offered."""
    run = pairs(desk, 12)
    assert desk.go("--apply", run, answers=approve("TRY 10")) == 0
    real = cleanup._Sight.part
    monkeypatch.setattr(cleanup._Sight, "part", lambda self: {**real(self), "editable": {**self.editable, "new": True}})
    assert desk.go("--apply", run, answers=approve(2)) == 1 and desk.said("plan the cleanup again")
    assert desk.said("10 merged, 2 skipped (changed since approval)") and not desk.said("To go on with")
    assert desk.go("--check", run) in (0, 1) and not desk.said("To go on with") and desk.fake.merges == 10


def test_a_list_open_in_a_spreadsheet_is_no_crash(desk: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    run, real = pairs(desk, 12), review_lists.save

    def save(path: Path, *rest: Any) -> None:
        if path.name == api.PLANNED:
            raise PermissionError(13, "in use")
        real(path, *rest)

    monkeypatch.setattr(review_lists, "save", save)
    assert desk.go("--apply", run, answers=approve(12)) == 1 and desk.said("close it if it is open")
    assert desk.fake.merges == 0


def test_a_group_whose_merge_was_refused_leaves_the_rest_alone(desk: Desk) -> None:
    only(desk, **GROUP)
    run = desk.planned()
    asked = answers(desk, Response(400, {}, json.dumps({"category": "VALIDATION_ERROR"}).encode()))
    assert desk.go("--apply", run, answers=approve(2)) == 1 and asked == ["2"]
    assert [m["status"] for m in _merges(desk, run)] == ["failed", "skipped_changed"]
