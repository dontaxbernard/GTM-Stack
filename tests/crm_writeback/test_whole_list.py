"""One cleanup for every duplicate with a yes, however many: whole groups at once, a trial first, going on after a stop,
and waiting for a CRM that is busy or away. Against the made-up HubSpot account of `test_cleanup`."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_cleanup as cli
from gtm_stack.core.client import Request, Response
from gtm_stack.crm_writeback import cleanup, hubspot, pace, twins, worklist
from gtm_stack.crm_writeback import desk as api
from tests.crm_writeback.manager import confirmed
from tests.crm_writeback.test_cleanup import CONFIRM, SETTINGS, Desk, cut_off, only, seed
from tests.crm_writeback.test_writeback import ENV, _json

ALL = {**SETTINGS, "max_merges": "all"}


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    d = Desk(tmp_path)
    d.on(ALL)
    seed(d.out, "hubspot", d.fake.records["companies"], ("51",))
    yield d


def _opened(desk: Desk) -> AbstractContextManager[api.Desk]:
    return api.opened("acme", "hubspot", db=desk.db, out=desk.out, env=ENV, transport=desk.fake, sleep=lambda s: None)


def pairs(desk: Desk, n: int) -> str:
    """The plan for `n` pairs of companies, all with a yes: 1 stays and 1001 goes, and so on."""
    desk.fake.new_ids = False
    only(desk, **{f"c{i + 1000 * k}": (f"Firm {i}", f"firm{i}.example") for i in range(1, n + 1) for k in (0, 1)})
    return desk.planned()


def approve(n: int | str) -> tuple[str, str]:
    return "Ana Ruiz", f"MERGE {n}" if isinstance(n, int) else n


def merges(desk: Desk) -> list[str]:
    """The record each merge sent was to take away, in turn."""
    return [json.loads(r.body or b"")["objectIdToMerge"] for r in desk.fake.sent if r.url.endswith("/merge")]


def answers(desk: Desk, *replies: Callable[[Request], Response | None] | Response | None) -> list[str]:
    """What HubSpot says to the next merges, one after another; None lets it do the merge. Returns those asked for."""
    real, left, asked = desk.fake.send, list(replies), list[str]()

    def send(request: Request, timeout: float) -> Response:
        if not request.url.endswith("/merge"):
            return real(request, timeout)
        asked.append(json.loads(request.body or b"")["objectIdToMerge"])
        reply = left.pop(0) if left else None
        said = reply(request) if callable(reply) else reply
        return real(request, timeout) if said is None else said

    desk.fake.send = send  # type: ignore[method-assign]
    return asked


# --- no limit --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("said", "limit"), [("all", wb.ALL), ("0", 0), ("250000", 250000)])
def test_the_limit_is_all_or_a_number_and_off_when_nobody_set_it(said: str, limit: int) -> None:
    assert wb.max_merges({"max_merges": said}) == limit and wb.max_merges({}) == 0


def test_every_pair_with_a_yes_goes_in_one_run_on_one_yes(desk: Desk) -> None:
    run = pairs(desk, 130)
    assert not desk.said("wait for the next cleanup")
    assert desk.go("--apply", run, answers=approve(130)) == 0, desk.lines
    assert desk.fake.merges == 130 and len(desk.fake.records["companies"]) == 130
    assert sum(line.startswith("Step") for line in desk.lines) == 2  # one name and one yes
    assert [x.strip() for x in desk.lines if x.startswith("  merge ") and x.endswith("...")] == [
        f"merge {n} of 130 ..." for n in (1, 26, 51, 76, 101, 126, 130)]  # fmt: skip


def test_a_long_list_shows_the_doubtful_ones_first_and_a_file_has_them_all(desk: Desk) -> None:
    desk.fake.new_ids = False
    firms = {f"c{i + 1000 * k}": (f"Firm {i}", f"firm{i}.example") for i in range(1, 60) for k in (0, 1)}
    only(desk, **firms, c90=("Zed", "zed.example"), c91=("Zed Europe", "zed.example"))
    run = desk.planned()
    assert desk.go("--apply", run, answers=("Ana Ruiz", "")) == 1
    shown = [x for x in desk.lines if x.startswith("  merge company")]
    assert len(shown) == cli.LISTED and "CHECK FIRST" in shown[0] and "CHECK FIRST" not in "".join(shown[1:])
    assert desk.said("and 10 more. Every merge, on a line of its own: ")
    rows = desk.rows(desk.run_dir(run) / api.PLANNED)
    assert len(rows) == 60 and sum(bool(r["check_first"]) for r in rows) == 1
    assert rows[0] == {"record": "company", "merged_away": "Firm 1", "its_id": "1001", "into": "Firm 1",
                       "id_that_stays": "1", "check_first": "",
                       "values_left_out": "domain: firm1.example (stays firm1.example)"} | {
                           "values_left_out": rows[0]["values_left_out"]}  # fmt: skip


def test_how_long_it_takes_is_said_before_the_yes(desk: Desk) -> None:
    run = pairs(desk, 30)
    desk.go("--apply", run, answers=("Ana Ruiz", ""))
    assert desk.said("All of them take about 12 minutes") and desk.said("go on where it stopped")
    assert [api._hours(s) for s in (700, 7200, 47 * 3600, 5 * 86400)] == ["12 minutes", "2 hours", "47 hours", "5 days"]


def test_a_group_whose_middle_is_blocked_goes_as_far_as_its_yeses_do(desk: Desk) -> None:
    """3 was to go into 2, and 2 into 1. The CRM links 1 and 2 as parent and child, so 3 goes into 2 only."""
    only(desk, c1=("Acme Inc", "acme.example"), c2=("Acme, Inc.", "acme.test"), c3=("Acme Europe", "acme.test"))
    desk.fake.links["1"]["companies"] = ["2"]
    run = desk.planned()
    assert desk.said("not merging 2 into 1: the two companies are linked as parent and child")
    assert desk.go("--apply", run, answers=approve(1)) == 0, desk.lines
    assert [(m["keep_id"], m["merge_id"]) for m in _merges(desk, run)] == [("2", "3")]


def _merges(desk: Desk, run: str) -> list[dict[str, str]]:
    with desk.conn() as conn:
        return [m for m in cleanup.merges(conn, "acme", run) if m["status"] not in ("blocked", "declined")]


def test_when_the_middle_of_a_group_is_skipped_in_the_run_the_ones_behind_it_stay(desk: Desk) -> None:
    """Nobody said that 3 is the same as 1 but by way of 2, and 2 is not what it was any more."""
    only(desk, c1=("Acme Inc", "acme.example"), c2=("Acme, Inc.", "acme.test"), c3=("Acme Europe", "acme.test"))
    run = desk.planned()
    desk.fake.records["companies"]["2"]["city"] = "Napa"
    assert desk.go("--apply", run, answers=approve(2)) == 0, desk.lines
    assert desk.fake.merges == 0 and [m["status"] for m in _merges(desk, run)] == ["skipped_changed"] * 2
    assert _merges(desk, run)[1]["detail"] == "it was to go with record 2, which was not merged"


# --- a trial first ---------------------------------------------------------------------------------------------------


def test_a_trial_is_suggested_makes_a_few_merges_and_the_same_command_does_the_rest(desk: Desk) -> None:
    run = pairs(desk, 25)
    assert desk.go("--apply", run, answers=approve("TRY 10")) == 0, desk.lines
    assert desk.said("WE SUGGEST A SMALL TRIAL FIRST. Type TRY 10") and desk.fake.merges == 10
    assert desk.said("tried") and desk.said("Open these in your CRM")
    links = [x for x in desk.lines if "https://app.hubspot.com/contacts/4242/record/0-2/" in x]
    assert len(links) == 10 and links[0].strip().startswith("company Firm 1 into Firm 1: ")
    assert desk.said("do the other 15 within 7 days") and desk.lines[-1].endswith(f"--apply {run}'")
    outcomes = [r["outcome"] for r in desk.rows(desk.run_dir(run) / "result.csv")]
    assert sorted(set(outcomes)) == ["merged", "not reached"] and outcomes.count("merged") == 10
    assert desk.go("--apply", run, answers=approve(15)) == 0, desk.lines
    assert desk.said("goes on with a cleanup that stopped: 10 of its 25 merges were made or skipped before")
    assert desk.fake.merges == 25 and len(set(merges(desk))) == 25
    assert desk.go("--apply", run, answers=approve(15)) == 1 and desk.said("is applied")


@pytest.mark.parametrize(("typed", "made"), [
    ("TRY 3", 3), (" TRY 24 ", 24), ("TRY 25", 0), ("TRY 0", 0), ("TRY -1", 0), ("TRY", 0), ("try 10", 0),
    ("TRY 10 AND CHANGE 1", 0), ("TRY 9999999999", 0), ("TRY ²", 0), ("TRY 10\nMERGE 25", 0)])  # fmt: skip
def test_any_smaller_number_can_be_tried_and_nothing_else(desk: Desk, typed: str, made: int) -> None:
    run = pairs(desk, 25)
    assert desk.go("--apply", run, answers=approve(typed)) == (made == 0)
    assert desk.fake.merges == made and (made > 0 or desk.said("not confirmed; nothing changed"))


def test_the_corrections_go_with_the_trial_and_are_part_of_what_is_typed(desk: Desk) -> None:
    firms = {f"c{i + 1000 * k}": (f"Firm {i}", f"firm{i}.example") for i in range(1, 13) for k in (0, 1)}
    only(desk, **firms, c5000=("Zed", "zed.example"))
    desk.fake.records["companies"]["5000"]["city"] = " Las  Vegas"
    run = desk.planned(c5000="Ely")
    assert desk.go("--apply", run, answers=approve("TRY 2")) == 1 and desk.fake.writes() == 0
    assert desk.go("--apply", run, answers=approve("TRY 2 AND CHANGE 1")) == 0, desk.lines
    assert desk.fake.records["companies"]["5000"]["city"] == "Ely" and desk.fake.merges == 2
    assert desk.go("--apply", run, answers=approve("MERGE 10 AND CHANGE 1")) == 1  # that one is done
    assert desk.go("--apply", run, answers=approve("MERGE 10")) == 0, desk.lines
    assert desk.said("1 corrected, 12 merged")


def test_a_short_list_has_no_trial(desk: Desk) -> None:
    run = desk.planned()
    assert desk.go("--apply", run, answers=approve("TRY 1")) == 1 and not desk.said("TRIAL")


def test_a_trial_does_not_split_what_goes_with_another(desk: Desk) -> None:
    """A trial of the first merge of a group takes the first of the group, never one that has to wait for it."""
    firms = {f"c{i + 1000 * k}": (f"Firm {i}", f"firm{i}.example") for i in range(1, 11) for k in (0, 1)}
    only(desk, c1=("Acme Inc", "acme.example"), c2=("Acme, Inc.", "acme.test"), c3=("Acme Europe", "acme.test"),
         **{k.replace("c", "c9"): v for k, v in firms.items()})  # fmt: skip
    run = desk.planned()
    assert desk.go("--apply", run, answers=approve("TRY 11")) == 0, desk.lines
    assert "3" not in merges(desk) and len(merges(desk)) == 11
    assert desk.go("--apply", run, answers=approve(1)) == 0 and merges(desk)[-1] == "3"
    assert [r["name"] for r in desk.fake.records["companies"].values()].count("Acme Inc") == 1


# --- going on --------------------------------------------------------------------------------------------------------


def test_a_run_that_was_cut_off_goes_on_after_a_check(desk: Desk) -> None:
    run = pairs(desk, 4)
    cut_off(desk, run, approve(4))
    assert desk.go("--apply", run, answers=approve(3)) == 1 and desk.said("was cut off: check what it did first")
    desk.go("--check", run)
    assert desk.said("To go on with the other 3 within 7 days")
    assert desk.go("--apply", run, answers=approve(3)) == 0, desk.lines
    assert desk.fake.merges == 4 and len(set(merges(desk))) == 4


def test_a_group_goes_on_from_what_its_first_merges_left(desk: Desk) -> None:
    only(desk, c1=("Acme Inc", "acme.example"), c2=("Acme, Inc.", "acme.test"), c3=("Acme Europe", "acme.test"),
         c4=("ACME Europe", "acme.test"))  # fmt: skip
    run = desk.planned()
    asked = answers(desk, None, Response(401, {}, b"{}"))
    assert desk.go("--apply", run, answers=approve(3)) == 1 and desk.said("no longer takes this key")
    assert asked == ["2", "3"] and [m["status"] for m in _merges(desk, run)] == ["merged", "planned", "planned"]
    assert desk.go("--apply", run, answers=approve(2)) == 0, desk.lines
    (left,) = desk.fake.links.values()
    assert sorted(left["notes"]) == ["91", "92", "93", "94"] and asked == ["2", "3", "3", "4"]


def test_a_line_cut_off_in_the_journal_only_leaves_its_group_alone(desk: Desk) -> None:
    only(desk, c1=("Acme Inc", "acme.example"), c2=("Acme, Inc.", "acme.test"), c3=("Acme Europe", "acme.test"))
    run = desk.planned()
    answers(desk, None, Response(401, {}, b"{}"))
    desk.go("--apply", run, answers=approve(2))
    path = desk.run_dir(run) / cleanup.MERGED
    path.write_text(path.read_text()[:40] + "\n[]\n{}\n")
    assert desk.go("--apply", run, answers=approve(1)) == 0, desk.lines
    assert desk.fake.merges == 1 and _merges(desk, run)[1]["status"] == "skipped_changed"


def test_what_someone_changed_since_the_trial_is_left_alone(desk: Desk) -> None:
    run = pairs(desk, 12)
    desk.go("--apply", run, answers=approve("TRY 3"))
    desk.fake.records["companies"]["7"]["city"] = "Napa"
    assert desk.go("--apply", run, answers=approve(9)) == 0 and desk.said("1 skipped"), desk.lines
    assert "1007" in desk.fake.records["companies"] and desk.fake.merges == 11


def _old(desk: Desk, run: str) -> None:
    with desk.conn() as conn:
        conn.execute("UPDATE crm_write_runs SET made_at = '2026-12-01T00:00:00Z' WHERE run_id = ?", (run,))


def _settings(desk: Desk, run: str) -> None:
    desk.on({**ALL, "max_records": "7"})


def _correction(desk: Desk, run: str) -> None:
    with desk.conn() as conn:
        conn.execute("UPDATE crm_write_runs SET status = 'stopped' WHERE run_id = ?", (run,))


def _look(desk: Desk, run: str) -> None:
    with desk.conn() as conn:
        conn.execute("UPDATE crm_merges SET status = 'merged_check' WHERE run_id = ? AND position = 0", (run,))


def _file(desk: Desk, run: str) -> None:
    path = desk.run_dir(run) / "before.csv"
    path.write_text(path.read_text() + " ")


def _no(desk: Desk, run: str) -> None:
    desk.edit(worklist.MERGES, lambda r: r.update(decision="no") if r["keep_name"] == "Firm 12" else None)


def _account(desk: Desk, run: str) -> None:
    desk.fake.portal = 7


@pytest.mark.parametrize(("change", "why"), [
    (_old, "is older than 7 days"), (_settings, "settings changed"), (_correction, "not every correction"),
    (_look, "needs a look before it goes on"), (_file, "changed after it was saved"), (_no, "was answered no"),
    (_account, "was planned on another hubspot account"),
])  # fmt: skip
def test_a_run_goes_on_only_while_nothing_it_rests_on_changed(desk: Desk, change: Callable[[Desk, str], None],
                                                              why: str) -> None:  # fmt: skip
    run = pairs(desk, 12)
    desk.go("--apply", run, answers=approve("TRY 3"))
    change(desk, run)
    assert desk.go("--apply", run, answers=approve(9)) == 1 and desk.said(why), desk.lines
    assert desk.fake.merges == 3


# --- a CRM that is busy, away or says no --------------------------------------------------------------------------------


def test_a_pair_the_crm_refuses_is_named_and_the_rest_goes_on(desk: Desk) -> None:
    run = pairs(desk, 5)
    asked = answers(desk, None, _json(400, {"category": "VALIDATION_ERROR"}))
    assert desk.go("--apply", run, answers=approve(5)) == 1  # it doesn't read as finished
    assert desk.said("4 merged") and desk.said("1 merge(s) did not happen") and len(asked) == 5
    (row,) = (r for r in desk.rows(desk.run_dir(run) / "result.csv") if r["outcome"] == "failed")
    assert (row["merged_record_id"], row["detail"]) == (asked[1], "VALIDATION_ERROR")
    assert {row["record_id"], asked[1]} <= set(desk.fake.records["companies"])


def test_three_refusals_in_a_row_stop_the_run_and_two_do_not(desk: Desk) -> None:
    run, no = pairs(desk, 9), _json(403, {"category": "MISSING_SCOPES"})
    asked = answers(desk, no, no, None, no, no, no)
    assert desk.go("--apply", run, answers=approve(9)) == 1
    assert desk.said("the CRM refused 3 merges in a row (MISSING_SCOPES)") and len(asked) == 6
    assert desk.fake.merges == 1 and desk.said("To go on with the other 3")


@pytest.mark.parametrize("busy", [_json(429, {}), Response(403, {}, b'[{"errorCode": "REQUEST_LIMIT_EXCEEDED"}]')])
def test_a_merge_turned_away_by_a_full_crm_is_asked_for_again_later(desk: Desk, busy: Response) -> None:
    run = pairs(desk, 3)
    asked = answers(desk, None, busy, busy, busy)
    assert desk.go("--apply", run, answers=approve(3)) == 0, desk.lines
    one, two, three = (m["merge_id"] for m in _merges(desk, run))
    assert asked == [one, two, two, two, two, three] and desk.waited[-3:] == [60, 300, pace.LOOK_AGAIN]
    assert desk.said("The CRM takes no more calls for now") and desk.fake.merges == 3


def test_a_crm_that_stays_full_for_a_day_stops_the_run_and_it_can_go_on(desk: Desk) -> None:
    run, real = pairs(desk, 3), desk.fake.send
    asked = answers(desk, *[_json(429, {})] * 1000)
    assert desk.go("--apply", run, answers=approve(3)) == 1 and desk.said("taking no more calls for now")
    assert set(asked) == {"1001"} and pace.GIVE_UP <= sum(desk.waited) < pace.GIVE_UP + 3600
    desk.fake.send = real  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=approve(3)) == 0 and desk.fake.merges == 3


def test_it_waits_when_the_calls_of_the_day_run_low(desk: Desk) -> None:
    run, real, left = pairs(desk, 3), desk.fake.send, [1000]

    def send(request: Request, timeout: float) -> Response:
        got = real(request, timeout)
        left[0] = 1000 if sum(desk.waited) > 3000 else 50 if desk.fake.merges == 2 else left[0]
        return Response(got.status, {"X-HubSpot-RateLimit-Daily": "1000",
                                     "X-HubSpot-RateLimit-Daily-Remaining": str(left[0])}, got.body)  # fmt: skip

    desk.fake.send = send  # type: ignore[method-assign]
    assert desk.go("--apply", run, answers=approve(3)) == 0, desk.lines
    assert desk.waited == [pace.LOOK_AGAIN] * 4 and desk.fake.merges == 3
    assert desk.said("The CRM has 5% of its calls for a day left")


def _landed(desk: Desk) -> Callable[[Request], Response]:
    def reply(request: Request) -> Response:
        body = json.loads(request.body or b"")
        desk.fake._merge(body["primaryObjectId"], body["objectIdToMerge"])
        return _json(503, {})

    return reply


@pytest.mark.parametrize("landed", [True, False])
def test_a_lost_answer_is_settled_by_looking_and_the_run_goes_on(desk: Desk, landed: bool) -> None:
    run = pairs(desk, 3)
    asked = answers(desk, _landed(desk) if landed else _json(503, {}))
    assert desk.go("--apply", run, answers=approve(3)) == (not landed), desk.lines
    assert asked == [m["merge_id"] for m in _merges(desk, run)]  # never sent twice
    assert desk.said("Waiting 10 minutes, then looking whether it was made") and max(desk.waited) > 600
    first = _merges(desk, run)[0]
    assert (first["status"], first["detail"]) == (("merged", None) if landed else ("failed", "never landed"))


def test_the_kill_switch_stops_a_long_run_between_two_merges(desk: Desk) -> None:
    run = pairs(desk, 4)

    def off() -> None:
        with desk.conn() as conn:
            conn.execute("UPDATE integrations SET enabled = 0")

    desk.fake.on_merge = off
    assert desk.go("--apply", run, answers=approve(4)) == 1 and desk.said("write-back was turned off during the run")
    assert desk.fake.merges == 1


def test_ctrl_c_between_the_questions_and_in_the_run_says_what_to_do(desk: Desk) -> None:
    run = desk.planned()
    cut_off(desk, run, CONFIRM)
    text = "\n".join(desk.lines)
    assert re.search(r"What was merged stays merged.*--check " + run + r".*--apply " + run, text)
    assert "Traceback" not in text


# --- where a merged record opens -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("stop", [EOFError, KeyboardInterrupt])
def test_no_answer_to_a_question_means_no(desk: Desk, stop: type[BaseException]) -> None:
    run = desk.planned()

    def ask(words: str) -> str:
        raise stop

    with _opened(desk) as d, pytest.raises(wb.WritebackError, match="stopped, and nothing was sent"):
        cli.ask_twice(confirmed(d, run), "acme", desk.lines.append, ask, "the command")
    assert desk.fake.merges == 0


@pytest.mark.parametrize(("reply", "then"), [(_json(429, {}), "the CRM is busy or away, so try again later"),
                                             (_json(403, {}), "give the connection that access")])  # fmt: skip
def test_a_list_that_could_not_be_read_says_what_to_do(desk: Desk, reply: Response, then: str) -> None:
    desk.fake.send = lambda request, timeout: reply  # type: ignore[method-assign]
    with _opened(desk) as d, pytest.raises(wb.WritebackError) as err:
        twins.read(d.adapter, d.client, "contacts", ["51"], {}, lambda i: (i, ""))
    assert str(err.value).startswith(f"the contacts could not be read (HTTP {reply.status}): {then}")


def test_a_result_file_a_spreadsheet_spoiled_gives_no_links_and_no_crash(desk: Desk) -> None:
    run = pairs(desk, 12)
    desk.go("--apply", run, answers=approve("TRY 2"))
    path = desk.run_dir(run) / "result.csv"
    with desk.conn() as conn:
        assert len(api.left_by(conn, "acme", run, desk.run_dir(run))) == 2
        path.write_text(path.read_text(encoding="utf-8-sig").replace("company", "firm"))
        assert api.left_by(conn, "acme", run, desk.run_dir(run)) == []
        path.write_bytes(b"\xff\xfe;;")
        assert api.left_by(conn, "acme", run, desk.run_dir(run)) == []


def test_each_kind_of_record_has_its_own_page() -> None:
    assert {o: hubspot.ADAPTER.page("7", o, "9").split("/record/")[1] for o in hubspot.OBJECT} == {
        "accounts": "0-2/9", "contacts": "0-1/9", "opportunities": "0-3/9"}  # fmt: skip
