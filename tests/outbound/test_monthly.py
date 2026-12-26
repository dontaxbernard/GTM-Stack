"""The owner's monthly results: every number tied to our work, with wrong credit planted one case at a time."""

import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack import revenue
from gtm_stack.crm_writeback import hubspot
from gtm_stack.data import engine_link
from gtm_stack.outbound import by_hand, monthly
from tests.crm_writeback import test_cleanup as cleanup
from tests.crm_writeback import test_writeback as writeback
from tests.data import engine_folder
from tests.outbound.monthly_world import MONTH, NOW, World, at, credited, days

ANA, BEN = "ana@birch.example", "ben@birch.example"


@pytest.fixture
def los_angeles(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


# --- deals we may take credit for ------------------------------------------------------------------------------------


def test_a_deal_opened_after_a_yes_is_ours_and_counted_as_won_when_the_crm_says_so() -> None:
    r = credited().report()
    assert (str(r.new_deals), str(r.won), r.left_out) == ("1", "1", [])
    assert r.deals == r.won_deals == [monthly.Deal("d1", "Birch", 1000, "won")]


def _only(w: World, **change: Any) -> None:
    w.tables["opportunities"][0].update(change)


def _event(w: World, when: str) -> None:
    for table in ("outreach_log", "outreach_answers"):
        w.conn.execute(f"UPDATE {table} SET at = ?", (when,))


def _answers(w: World, change: str) -> None:
    """Changes the recorded answers behind everybody's back, in both places they are kept."""
    w.conn.execute(f"UPDATE outreach_log SET {change} WHERE event = 'interested'")
    w.conn.execute("DELETE FROM outreach_answers")


WRONG: dict[str, Callable[[World], Any]] = {
    "opened the same day they said yes": lambda w: _only(w, created_at=at("12-05", 14)),
    "opened before they said yes": lambda w: _only(w, created_at=at("12-03")),
    "opened 91 days after": lambda w: _event(w, at("09-08")),
    "yes came before we reached out": lambda w: w.conn.execute("UPDATE email_sends SET at = ?", (at("12-06"),)),
    "we never reached that person": lambda w: w.conn.execute("DELETE FROM email_sends WHERE to_sha256 IS NOT NULL"),
    "it was our own test email": lambda w: w.conn.execute("UPDATE email_sends SET message_id = 'email-test.1'"),
    "another business of ours emailed them": lambda w: w.conn.execute("UPDATE email_sends SET tenant = 'other'"),
    "the yes was given to another business": lambda w: _answers(w, "tenant = 'elsewhere'"),
    "they never answered": lambda w: _answers(w, "event = 'shown'"),
    "they asked us to stop first": lambda w: w.says(ANA, "stop", at("12-06")),
    "they said no after the yes": lambda w: w.says(ANA, "not_interested", at("12-08"), channel="phone"),
    "they said no and then nothing more": lambda w: (w.says(ANA, "not_interested", at("12-06")),
                                                     w.says(ANA, "interested", at("12-08"))),
    "they unsubscribed first": lambda w: w.opted_out(ANA, at("12-06")),
    "they called it spam": lambda w: w.opted_out(ANA, at("12-08"), kind="complaint"),
    "already a customer": lambda w: w.deal("old", "birch", at("03-01"), won=at("04-01")),
    "a deal was open already": lambda w: w.deal("old", "birch", at("03-01")),
    "a deal with no date was there": lambda w: w.deal("old", "birch", ""),
    "a deal was lost the day they said yes": lambda w: w.deal("old", "birch", at("03-01"), lost=at("12-05")),
    "the person is in two companies": lambda w: w.company("cedar", ANA),
    "the person is at another company": lambda w: w.tables["contacts"][0].update(account_id="gone"),
    "the deal is at another company": lambda w: _only(w, account_id="cedar"),
    "opened and won in another month": lambda w: _only(w, created_at=at("2027-01-01"), closed_at=at("2027-01-02")),
    "the deal has no created date": lambda w: _only(w, created_at=""),
}


@pytest.mark.parametrize("plant", WRONG.values(), ids=WRONG)
def test_planted_wrong_credit_is_never_counted(plant: Callable[[World], Any]) -> None:
    w = credited()
    w.company("cedar") if plant is WRONG["the deal is at another company"] else None
    plant(w)
    w.emailed("else@dune.example", at("12-01"))  # so a page with no other outreach isn't "not measured"
    r = w.report()
    assert (r.new_deals.value, r.won.value, r.deals, r.won_deals) == (0, 0, [], [])


def _reasons(w: World) -> list[str]:
    return w.report().left_out


WHY: dict[str, tuple[Callable[[World], Any], str]] = {
    "no date": (lambda w: _only(w, created_at=""), "with no created date in the CRM"),
    "too soon": (lambda w: _only(w, created_at=at("12-05")), "not opened in the 90 days after a yes"),
    "never contacted": (lambda w: w.conn.execute("UPDATE email_sends SET to_sha256 = 'x'"),
                        "after a yes from someone we have no record of contacting first"),
    "stopped": (lambda w: w.opted_out(ANA, at("12-07")), "opened after they said no or asked us to stop"),
    "two companies": (lambda w: w.company("cedar", ANA), "after a yes from someone the CRM lists at two companies"),
    "a customer": (lambda w: w.deal("old", "birch", at("03-01"), won=at("04-01")),
                   "at a company that already had a deal")}  # fmt: skip


@pytest.mark.parametrize("plant, why", WHY.values(), ids=WHY)
def test_what_was_seen_but_not_counted_is_said_with_the_true_reason(plant: Callable[[World], Any], why: str) -> None:
    w = credited()
    plant(w)
    assert _reasons(w) == [f"1 deal {why}"]


def test_people_the_crm_does_not_hold_are_said() -> None:
    w = credited()
    w.log("cy@cedar.example", "meeting", at("12-09"))
    assert _reasons(w) == ["1 meeting with people we have no record of contacting first",
                           "1 yes from people who aren't in the CRM"]  # fmt: skip


def test_an_old_lost_deal_does_not_stop_a_new_one_and_the_ninetieth_day_counts() -> None:
    w = credited()
    w.deal("old", "birch", at("03-01"), lost=at("04-01"))
    r = w.report()
    assert [d.key for d in r.deals] == ["d1"] and str(r.won) == "1"
    w = credited()
    w.conn.execute("UPDATE email_sends SET at = ?", (at("09-01"),))
    _event(w, at("09-09"))
    assert str(w.report().new_deals) == "1"


def test_repeat_orders_after_the_first_are_not_ours() -> None:
    """They said yes in September and bought in October. The orders in December come from a customer."""
    w = World()
    w.company("birch", ANA)
    w.emailed(ANA, at("09-08"))
    w.says(ANA, "interested", at("09-10"))
    w.deal("first", "birch", at("09-20"), won=at("10-01"))
    w.deal("again", "birch", at("12-02"))
    w.deal("more", "birch", at("12-05"), won=at("12-06"))
    w.checked()
    r = w.report()
    assert (str(r.new_deals), str(r.won)) == ("0", "0")
    assert r.left_out == ["2 deals at a company that already had a deal"]
    w = credited()
    w.deal("sooner", "birch", at("12-07"))
    assert [d.key for d in w.report().deals] == ["sooner"]


def test_a_second_yes_counts_even_when_the_first_was_taken_back() -> None:
    w = credited()
    w.conn.executescript("DELETE FROM outreach_log; DELETE FROM outreach_answers")
    w.emailed(ANA, at("11-19"))
    assert w.says(ANA, "interested", at("11-20")) == "recorded"
    w.says(ANA, "not_interested", at("11-25"))
    w.says(ANA, "interested", at("12-05"))
    assert str(w.report().new_deals) == "1"


def test_a_second_yes_on_the_same_channel_and_a_later_no_keep_what_was_earned() -> None:
    w = credited()
    w.conn.executescript("DELETE FROM outreach_log; DELETE FROM outreach_answers; UPDATE email_sends SET at = "
                         "'2026-06-01T12:00:00.000Z'")  # fmt: skip
    w.says(ANA, "interested", at("06-02"))
    assert w.says(ANA, "interested", at("12-05")) == "was already recorded, and this day is kept too"
    assert w.says(ANA, "interested", at("12-05")) == "was already recorded"
    assert str(w.report().new_deals) == "1"
    w.says(ANA, "not_interested", at("12-15"))  # after the deal was opened
    assert str(w.report().new_deals) == "1"
    w.says(ANA, "meeting", at("12-16"))
    w.says(ANA, "meeting", at("2027-01-01"))
    assert str(w.report().meetings) == "1"
    by_hand.undo(w.conn, "acme", "email", "meeting", ANA)
    by_hand.undo(w.conn, "acme", "email", "interested", ANA)
    r = w.report()
    assert (str(r.new_deals), str(r.meetings)) == ("0", "0")


def test_a_meeting_is_a_yes() -> None:
    w = credited()
    w.conn.executescript("DELETE FROM outreach_log; DELETE FROM outreach_answers")
    w.says(ANA, "meeting", at("12-05"))
    r = w.report()
    assert (str(r.new_deals), str(r.meetings)) == ("1", "1")


def test_a_yes_after_a_draft_is_not_ours_but_never_reads_as_zero() -> None:
    w = credited()
    w.conn.execute("UPDATE email_sends SET status = 'drafted'")
    r = w.report()
    why = "1 more yes came after an email left as a draft, and nobody knows if it was sent"
    assert [(str(f), f.why) for f in (r.new_deals, r.won, r.meetings)] == [("Not measured", why)] * 3
    w.company("cedar", "cy@cedar.example")
    w.emailed("cy@cedar.example", at("12-01"))
    w.says("cy@cedar.example", "interested", at("12-02"))
    w.deal("d2", "cedar", at("12-04"))
    assert (str((r := w.report()).new_deals), r.new_deals.why) == ("At least 1", why)


def test_a_win_with_no_close_date_makes_the_wins_at_least() -> None:
    w = credited()
    _only(w, closed_at="")
    r = w.report()
    assert (str(r.new_deals), str(r.won)) == ("1", "Not measured")
    assert r.won.why == "1 more won with no close date in the CRM"


def test_deals_follow_a_merged_company_even_round_in_a_circle_or_to_one_that_is_gone() -> None:
    for into in ("cedar", "gone", "birch"):
        w = credited()
        w.tables["accounts"][0]["merged_into"] = into
        w.company("cedar", into="birch" if into == "birch" else None)
        r = w.report()
        assert r.new_deals.value == 1 and r.deals[0].company == ("Cedar" if into == "cedar" else "Birch")
    w = credited()
    w.company("cedar", into="dune")
    w.company("dune", into="cedar")
    assert str(w.report().new_deals) == "1"


def test_a_stale_crm_copy_or_unread_answers_make_the_count_at_least_and_never_zero(los_angeles: None) -> None:
    w = credited()
    w.read = datetime(2026, 12, 25, tzinfo=UTC)  # 4 PM on December 24 in Los Angeles, where this report is made
    r = w.report()
    assert str(r.new_deals) == "At least 1" and r.new_deals.why == "the CRM was last read on December 24, 2026"
    assert str(r.meetings) == "0"
    w = credited()
    w.conn.execute("DELETE FROM integration_events WHERE event = 'replies checked'")
    _only(w, created_at=at("12-03"))
    r = w.report()
    assert str(r.new_deals) == str(r.meetings) == "Not measured"
    assert r.meetings.why == "nobody has marked gmail replies checked since the month ended"


def test_no_crm_copy_and_no_outreach_are_not_measured() -> None:
    w = credited()
    w.copy = "there is no complete copy of the CRM"
    r = w.report()
    assert [str(f) for f in (r.new_deals, r.won, r.revived)] == ["Not measured"] * 3 and r.crm_read is None
    w = World()
    r = w.report()
    assert {f.why for f in (r.new_deals, r.won, r.revived, r.meetings)} == {"no outreach is recorded yet"}


# --- deals revived --------------------------------------------------------------------------------------------------


def quiet(*, kind: str = "quiet", **more: Any) -> World:
    """A deal opened in March, listed on December 1; Ana, emailed on the 2nd, said yes on the 5th."""
    w = World()
    w.company("birch", ANA)
    w.deal("d1", "birch", at("03-01"), stage="proposal")
    w.listed("d1", at("12-01"), kind=kind, outcome="lost" if kind == "lost" else None, **more)
    w.emailed(ANA, at("12-02"))
    w.log(ANA, "interested", at("12-05"))
    w.checked()
    return w


@pytest.mark.parametrize("kind", ["quiet", "lost"])
def test_a_listed_deal_that_moves_after_a_yes_is_revived(kind: str) -> None:
    r = quiet(kind=kind).report()
    assert str(r.revived) == "1" and r.revived_deals == [monthly.Deal("d1", "Birch", 1000, "open")]
    assert str(r.new_deals) == "0" and "Deals revived</h2><ul><li>Birch: $1,000, open</li>" in monthly.to_html(r, "A")


def test_a_listed_deal_won_after_the_yes_is_revived_and_one_won_before_it_is_not() -> None:
    w = quiet()
    _only(w, outcome="won", closed_at=at("12-20"))
    assert str(w.report().revived) == "1"
    for closed in (at("12-05"), at("12-03")):
        _only(w, closed_at=closed)
        assert str(w.report().revived) == "0"


NOT_REVIVED: dict[str, Callable[[World], Any]] = {
    "it hasn't moved": lambda w: _only(w, stage="demo"),
    "it was lost": lambda w: _only(w, outcome="lost", closed_at=at("12-20")),
    "it was never listed": lambda w: w.conn.execute("UPDATE revenue_listed SET record_id = 'other'"),
    "another business listed it": lambda w: w.conn.executescript(
        "INSERT INTO revenue_listed SELECT 'acme', crm, 'x', '', kind, listed_at, '', '', 1, '', '' FROM "
        "revenue_listed; UPDATE revenue_listed SET tenant = 'other' WHERE record_id = 'd1'"),
    "it was a lead, not a deal": lambda w: w.conn.executescript(
        "INSERT INTO revenue_listed SELECT 'acme', crm, 'x', '', kind, listed_at, '', '', 1, '', '' FROM "
        "revenue_listed; UPDATE revenue_listed SET kind = 'new_lead' WHERE record_id = 'd1'"),
    "the yes came in another month": lambda w: (_event(w, at("2027-01-01"))),
    "the yes came 91 days later": lambda w: w.conn.execute("UPDATE revenue_listed SET listed_at = ?", (at("09-05"),)),
    "they took it back": lambda w: w.log(ANA, "stop", at("12-09")),
    "we never reached them": lambda w: w.conn.execute("UPDATE email_sends SET to_sha256 = 'x'"),
}  # fmt: skip


@pytest.mark.parametrize("plant", NOT_REVIVED.values(), ids=NOT_REVIVED)
def test_planted_wrong_revivals_are_never_counted(plant: Callable[[World], Any]) -> None:
    w = quiet()
    plant(w)
    r = w.report()
    assert (r.revived.value, r.revived_deals) == (0, [])


def test_a_second_yes_after_the_listing_revives_a_deal() -> None:
    w = quiet()
    w.conn.executescript("DELETE FROM outreach_log; DELETE FROM outreach_answers; UPDATE email_sends SET at = "
                         "'2026-11-01T12:00:00.000Z'")  # fmt: skip
    w.says(ANA, "interested", at("11-02"))
    assert str(w.report().revived) == "0"
    w.says(ANA, "interested", at("12-05"))
    assert str(w.report().revived) == "1"


def test_a_listed_deal_won_after_a_yes_in_an_earlier_month_is_said() -> None:
    w = quiet()
    w.conn.execute("UPDATE revenue_listed SET listed_at = ?", (at("11-01"),))
    w.conn.execute("UPDATE email_sends SET at = ?", (at("11-02"),))
    _event(w, at("11-05"))
    _only(w, outcome="won", closed_at=at("12-20"))
    r = w.report()
    assert str(r.revived) == "0"
    assert r.left_out == ["1 deal won after a yes in an earlier month: make that month's page again"]
    assert str(w.report(month=monthly.Month(date(2026, 11, 1))).revived) == "1"


def test_a_deal_already_counted_as_new_is_not_revived_too() -> None:
    w = credited()
    w.listed("d1", at("12-09"))
    w.log(ANA, "interested", at("12-12"), channel="phone")
    r = w.report()
    assert (str(r.new_deals), str(r.won), str(r.revived)) == ("1", "1", "0")


def test_interest_in_a_deal_that_has_not_moved_is_said() -> None:
    w = quiet()
    _only(w, stage="demo")
    assert w.report().left_out == ["1 deal quiet or lost, with a new yes, but not moving yet"]


def test_a_stage_the_list_hid_is_never_taken_for_a_move() -> None:
    """The list hides a stage that looks like a phone number or an address (`revenue.plain`)."""
    w = quiet()
    w.conn.execute("UPDATE revenue_listed SET stage = ?", (revenue.plain("call 212-555-0142"),))
    r = w.report()
    assert (str(r.revived), r.revived_deals) == ("Not measured", [])
    assert r.revived.why == "1 more may have moved: the list didn't keep the stage"
    _only(w, outcome="won", closed_at=at("12-20"))
    assert str(w.report().revived) == "1"


def test_revived_deals_need_a_list_with_lasting_ids() -> None:
    assert credited().report().revived.why == "no list of quiet and lost deals has been made yet"
    w = quiet()
    w.crm = "csv"
    assert w.report().revived.why == "a deal in a file has no lasting id to follow"


# --- meetings -------------------------------------------------------------------------------------------------------


def test_meetings_count_people_we_had_contacted() -> None:
    w = credited()
    w.log(ANA, "meeting", at("12-06"))
    w.log(ANA, "meeting", at("12-07"), channel="phone")  # the same person
    w.emailed(BEN, at("12-20"))
    w.log(BEN, "meeting", at("12-10"))  # before we wrote
    r = w.report()
    assert str(r.meetings) == "1" and r.left_out[0].startswith("1 meeting with people")
    w.log("cy@cedar.example", "sent", at("12-01"), channel="linkedin")
    w.log("di@dune.example", "no_answer", at("12-01"), channel="phone")
    w.log("ed@elm.example", "replied", at("12-01"), channel="phone")
    w.log("fay@fir.example", "accepted", at("12-01"), channel="linkedin")  # not something we did
    for who in ("cy@cedar", "di@dune", "ed@elm", "fay@fir"):
        w.log(f"{who}.example", "meeting", at("12-10"))
    r = w.report()
    assert str(r.meetings) == "At least 4" and "linkedin replies checked" in r.meetings.why
    w.checked(provider="linkedin")
    assert str(w.report().meetings) == "4"


def test_a_running_month_needs_answers_read_in_the_last_week() -> None:
    w = credited()
    now = datetime(2026, 12, 20, tzinfo=UTC)
    w.read = now
    w.conn.execute("UPDATE integration_events SET at = ?", (at("12-12"),))
    assert w.report(now=now).meetings.why.endswith("since last week")
    w.conn.execute("UPDATE integration_events SET at = ?", (at("12-14"),))
    r = w.report(now=now)
    assert str(r.meetings) == "0" and "The month isn&#x27;t over" not in (page := monthly.to_html(r, "Acme"))
    assert "The month isn't over, so these numbers can still grow." in page


# --- CRM records fixed ------------------------------------------------------------------------------------------------


def test_records_fixed_leave_out_scores_undone_failed_and_other_months() -> None:
    w = World()
    w.writeback()
    w.run()
    w.wrote("1", at("12-05"))
    w.wrote("1", at("12-05"), field="city", before="Reno")  # the same record
    w.wrote("1", at("12-05"), object="contacts")
    w.wrote("2", at("12-05"), field="gtm_score")
    for n, status in enumerate(("undone", "failed", "planned", "skipped_changed")):
        w.wrote(f"s{n}", at("12-05"), status=status)
    w.wrote("3", at("11-30"))
    w.run("o1", tenant="other")
    w.wrote("5", at("12-06"), run="o1", tenant="other")
    w.run("sf", crm="salesforce")
    w.wrote("6", at("12-06"), run="sf", crm="salesforce")
    r = w.report()
    assert (str(r.fixed), r.changes) == ("2", "0 duplicates merged, 2 blanks filled, 1 value corrected")
    w.wrote("7", at("12-06"), status="sending")
    assert str(w.report().fixed) == "At least 2"


def test_fixes_follow_the_real_write_back_through_undo_and_undo_again() -> None:
    """Scores and owners never count, an undone fix doesn't, one that was undone and put back again does, and one whose
    undo got no answer has to be checked."""
    w, fake = World(), writeback.FakeHubSpot()
    writeback.turn_on(w.conn, "hubspot", fake)
    now = datetime(2026, 12, 5, 12, tzinfo=UTC)

    def apply(preview: wb.Preview) -> str:
        wb.apply(w.conn, "acme", hubspot.ADAPTER, preview.run_id, client=writeback.yes(w.conn, "hubspot", fake),
                 who="ana", now=lambda: now)  # fmt: skip
        return preview.run_id

    def undo(run: str) -> str:
        nonlocal now
        now += days(0.1)
        return apply(wb.undo(w.conn, "acme", hubspot.ADAPTER, run, client=writeback.client(w.conn, "hubspot", fake),
                             now=now))  # fmt: skip

    def fixed() -> tuple[str, str]:
        r = w.report()
        return str(r.fixed), r.changes

    first = apply(wb.preview(
        w.conn, "acme", hubspot.ADAPTER, [
            writeback.ch("hubspot:1", "gtm_score", 50), writeback.ch("hubspot:2", "gtm_score", 60),
            writeback.ch("hubspot:1", "hubspot_owner_id", "88"), writeback.ch("hubspot:2", "gtm_tier", "a")],
        client=writeback.client(w.conn, "hubspot", fake), now=now))  # fmt: skip
    assert fixed() == ("1", "0 duplicates merged, 1 blank filled, 0 values corrected")
    second = undo(first)
    assert fixed()[0] == "0"
    undo(second)
    assert fixed() == ("1", "0 duplicates merged, 1 blank filled, 0 values corrected")
    fake.fail = "silent"  # HubSpot never says what happened to record 2
    third = [r["run_id"] for r in w.conn.execute("SELECT run_id FROM crm_write_runs ORDER BY made_at")][-1]
    undo(third)
    r = w.report()
    assert (str(r.fixed), r.fixed.why) == ("Not measured", "1 more change still to be checked in the CRM")
    fake.fail = None


def test_what_a_file_brought_in_is_not_a_fix_and_neither_is_taking_it_back() -> None:
    w = World()
    w.writeback()
    w.run()
    w.run("r2", undo_of="r1")
    for run in ("r1", "r2"):
        w.wrote(run, at("12-05"), run=run)
    w.conn.execute("INSERT INTO crm_loads (tenant, run_id, crm, status, files) VALUES "
                   "('acme', 'r1', 'hubspot', 'applied', '{}')")  # fmt: skip
    assert str(w.report().fixed) == "0"
    w.conn.execute("DELETE FROM crm_writes WHERE run_id = 'r2'")
    w.conn.execute("DELETE FROM crm_write_runs WHERE run_id = 'r2'")
    assert w.report().fixed.why == "no cleanup has been applied to the CRM yet"


def test_a_fix_belongs_to_the_month_it_was_made_in() -> None:
    w = World()
    w.writeback()
    w.run()
    w.wrote("1", at("11-30"), status="undone")
    w.run("u1", undo_of="r1")
    w.wrote("1", at("12-05"), run="u1")
    w.wrote("2", at("11-30"))
    w.wrote("2", at("12-05"), run="u1", status="sending")
    assert str(w.report().fixed) == "0"  # taking a fix back is no fix
    november = monthly.Month(date(2026, 11, 1))
    assert w.report(month=november).fixed.why == "1 more change still to be checked in the CRM"


def test_a_real_cleanup_is_counted_as_it_was_carried_out(tmp_path: Path) -> None:
    desk = cleanup.Desk(tmp_path)
    desk.on()
    cleanup.seed(desk.out, "hubspot", desk.fake.records["companies"], ("51",))
    run, now = desk.planned(c3="Fresno"), datetime.now(UTC)
    month = monthly.Month(now.astimezone().date().replace(day=1))
    for fixed, changes in (("Not measured", ""), ("3", "2 duplicates merged, 1 blank filled, 0 values corrected")):
        with desk.conn() as conn:
            r = monthly.build(conn, "acme", "hubspot", month, now, copy="no copy", decisions="no Engine")
        assert (str(r.fixed), r.changes) == (fixed, changes)
        assert fixed == "3" or desk.go("--apply", run, answers=cleanup.BOTH) == 0, desk.lines


def test_only_a_merge_that_was_checked_is_a_fixed_record() -> None:
    w = World()
    w.writeback()
    w.run()
    w.wrote("keep", at("12-05"))
    w.merged("9", at("12-05"))
    w.merged("8", at("11-05"))
    w.run(tenant="other")
    w.merged("7", at("12-05"), tenant="other")
    for status in ("declined", "blocked", "planned", "failed", "skipped_changed"):
        w.merged(status, at("12-05"), status=status)
    r = w.report()
    assert (str(r.fixed), r.changes) == ("2", "1 duplicate merged, 1 blank filled, 0 values corrected")
    for status in ("merged_check", "sending"):
        w.merged(status, at("12-05"), status=status)
    r = w.report()
    assert str(r.fixed) == "At least 2" and r.fixed.why == "2 more changes still to be checked in the CRM"


def test_no_cleanup_a_disconnected_crm_and_files_are_not_measured() -> None:
    w = World()
    w.writeback()
    w.run(status="previewed")
    assert w.report().fixed == monthly.Figure(None, "no cleanup has been applied to the CRM yet")
    w = World()
    w.run()
    w.wrote("1", at("12-05"))
    r = w.report()
    assert str(r.fixed) == "Not measured" and "can't be told from lead scores" in r.fixed.why
    w.merged("9", at("12-05"))
    assert str(w.report().fixed) == "At least 1"
    w.crm = "csv"
    assert w.report().fixed.why == "no cleanup has been applied to the files yet"


def test_a_cleanup_of_files_counts_every_value_it_changed() -> None:
    """No connection and no lead scores there: whatever changed in a file was a fix."""
    w = World()
    w.crm = "csv"
    w.run()
    w.wrote("1", at("12-05"))
    w.merged("9", at("12-05"))
    r = w.report()
    assert str(r.fixed) == "2" and r.fixed.why == ""


# --- tests ----------------------------------------------------------------------------------------------------------


def test_only_the_engines_own_verdict_names_a_winner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = engine_folder.make(tmp_path / "engine", monkeypatch)
    engine_folder.run_test(folder, "win", (1200, 12), (1200, 30))
    engine_folder.run_test(folder, "loss", (1200, 30), (1200, 12))
    engine_folder.run_test(folder, "none", (1200, 20), (1200, 21))
    engine_folder.run_test(folder, "typed", (1200, 12), (1200, 30), source="manual")
    engine_folder.run_test(folder, "unsafe", (1200, 12), (1200, 40), stops=60)
    engine_folder.run_test(folder, "older", (1200, 12), (1200, 30), start=engine_folder.START - days(30))
    engine_folder.run_test(folder, "running", (1200, 12), (1200, 30), conclude=False)
    r = credited().report(decisions=engine_link.read_tests(folder, "acme"))
    said = {t.verdict: t for t in r.tests}
    assert set(said) == {
        "Winner: “Question subject”", "Winner: “Statement subject”",
        "No clear winner between “Statement subject” and “Question subject”",
        "Early lead, not proven: “Question subject”",
        "Dropped: too many bounces, complaints or opt-outs for “Question subject”"}  # fmt: skip
    assert (str(r.winners), r.running, len(r.tests)) == ("2", 1, 5)
    assert said["Winner: “Question subject”"].detail == (
        "finished December 4, 2026. 30 positive replies from 1,200 delivered, against 12 from 1,200 for “Statement subject”")
    assert said["Winner: “Statement subject”"].detail.startswith("finished December 4, 2026. 30 positive")
    assert "nobody has checked them" in said["Early lead, not proven: “Question subject”"].detail
    page = monthly.to_html(r, "Acme")
    assert "Tests still running: 1." in page and "And 2 more tests" in page and page.index("Winner: ") < page.index("No clear")


def test_the_version_in_use_is_no_winner_when_it_broke_a_safety_limit(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    folder = engine_folder.make(tmp_path / "engine", monkeypatch)
    engine_folder.run_test(folder, "loss", (1200, 30), (1200, 12), control_stops=60)
    r = credited().report(decisions=engine_link.read_tests(folder, "acme"))
    assert str(r.winners) == "0" and [t.verdict for t in r.tests] == [
        "No winner: “Statement subject” did better, with too many bounces, complaints or opt-outs"]


# --- the page -------------------------------------------------------------------------------------------------------


def test_names_from_the_crm_cannot_change_the_page_or_push_it_onto_a_second_sheet() -> None:
    w = credited()
    w.tables["accounts"][0]["name"] = "<script>alert(1)</script> & " + "very long " * 40
    page = monthly.to_html(w.report(), "<b>Acme</b>", made_up=True)
    assert "<script>" not in page and "<b>Acme" not in page and "&lt;b&gt;Acme" in page and "very long " * 5 not in page
    assert "Made-up data: these are not real results." in page
    assert "Made-up data" not in monthly.to_html(w.report(), "Acme")
    w.tables["accounts"][0]["name"] = ""
    assert w.report().deals[0].company == "Unnamed company"


def test_long_lists_are_cut_with_the_rest_counted_biggest_first() -> None:
    w = World()
    w.checked()
    for n in range(8):
        w.company(f"firm{n}", f"p@firm{n}.example")
        w.emailed(f"p@firm{n}.example", at("12-01"))
        w.log(f"p@firm{n}.example", "interested", at("12-02"))
        w.deal(f"d{n}", f"firm{n}", at("12-08"), amount=n * 100 if n else None)
    r = w.report()
    page = monthly.to_html(r, "Acme")
    assert r.deals[0].company == "Firm7" and "And 3 more new deals" in page and "Firm2" not in page
    assert "$2,800, and 1 with no amount in the CRM" in page


@pytest.mark.parametrize("amounts, said", [
    ([None], "no amount in the CRM"), ([0], "no amount in the CRM"), ([1200, 300], "$1,500"),
    ([1200, -300], "$1,200, and 1 with no amount in the CRM")])  # fmt: skip
def test_money_is_the_crms_own_and_blank_amounts_are_named(amounts: list[int | None], said: str) -> None:
    assert monthly.money(monthly.Deal(str(n), "x", a, "open") for n, a in enumerate(amounts)) == said


def test_money_in_two_currencies_is_never_added_together() -> None:
    deals = [monthly.Deal(c or "", "x", 1000, "open", c) for c in (None, "USD", "CAD")]
    assert monthly.money(deals) == "CAD 1,000 + $2,000"


# --- days -----------------------------------------------------------------------------------------------------------


def test_days_are_local_but_a_crm_date_with_no_time_keeps_its_day(los_angeles: None) -> None:
    assert monthly.local_day("2027-01-01T05:00:00.000Z") == date(2026, 12, 31)
    assert monthly.crm_day("2027-01-01T05:00:00Z") == date(2026, 12, 31)
    assert monthly.crm_day("2027-01-01T00:00:00Z") == date(2027, 1, 1)
    assert MONTH.end == datetime(2027, 1, 1, 8, tzinfo=UTC)
    assert not MONTH.over(datetime(2027, 1, 1, 7, 59, tzinfo=UTC)) and MONTH.over(datetime(2027, 1, 1, 8, tzinfo=UTC))


@pytest.mark.parametrize("text", [None, "", "soon", "0001-01-01T05:00:00Z", "9999-12-31T00:00:00Z"])
def test_a_date_that_cannot_be_used_is_no_date(text: str | None, los_angeles: None) -> None:
    assert monthly.crm_day(text) is None


def test_the_month_asked_for() -> None:
    assert monthly.month_of("", NOW).first == date(2026, 12, 1)
    assert monthly.month_of("", datetime(2027, 3, 31, 12, tzinfo=UTC)).first == date(2027, 2, 1)
    assert monthly.month_of("2027-01", NOW).first == date(2027, 1, 1)
    for wrong in ("2027-02", "2026-13", "2026-1", "December", "1999-12", "2026-12-01"):
        with pytest.raises(ValueError, match="write the month like 2026-12"):
            monthly.month_of(wrong, NOW)
