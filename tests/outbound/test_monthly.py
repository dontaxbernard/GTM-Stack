"""The owner's monthly results: every number tied to our work, with wrong credit planted one case at a time."""

import time
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.data import engine_link
from gtm_stack.outbound import monthly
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
    w.conn.execute("UPDATE outreach_log SET at = ?", (when,))


WRONG: dict[str, Callable[[World], Any]] = {
    "opened the same day they said yes": lambda w: _only(w, created_at=at("12-05", 20)),
    "opened before they said yes": lambda w: _only(w, created_at=at("12-03")),
    "opened 91 days after": lambda w: _event(w, at("09-08")),
    "yes came before we reached out": lambda w: w.conn.execute("UPDATE email_sends SET at = ?", (at("12-06"),)),
    "we never reached that person": lambda w: w.conn.execute("DELETE FROM email_sends WHERE to_sha256 IS NOT NULL"),
    "the email was only drafted": lambda w: w.conn.execute("UPDATE email_sends SET status = 'drafted'"),
    "it was our own test email": lambda w: w.conn.execute("UPDATE email_sends SET message_id = 'email-test.1'"),
    "another business of ours emailed them": lambda w: w.conn.execute("UPDATE email_sends SET tenant = 'other'"),
    "the yes was given to another business": lambda w: w.conn.execute("UPDATE outreach_log SET tenant = 'other'"),
    "they only replied": lambda w: w.conn.execute("UPDATE outreach_log SET event = 'replied'"),
    "they asked us to stop first": lambda w: w.log(ANA, "stop", at("12-06")),
    "they said no after the yes": lambda w: w.log(ANA, "not_interested", at("12-08"), channel="phone"),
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


def test_what_was_seen_but_not_counted_is_said_with_why() -> None:
    w = credited()
    _only(w, created_at=at("12-05"))
    w.deal("undated", "birch", "")
    w.log("cy@cedar.example", "meeting", at("12-09"))
    assert w.report().left_out == ["1 meeting with people we have no record of contacting first",
                                   "1 deal not opened in the 90 days after they said they were interested",
                                   "1 deal with no created date in the CRM"]  # fmt: skip
    w = credited()
    w.deal("old", "birch", at("03-01"), won=at("04-01"))
    assert w.report().left_out == ["1 deal at companies that already had a deal"]


def test_an_old_lost_deal_does_not_stop_a_new_one_and_the_ninetieth_day_counts() -> None:
    w = credited()
    w.deal("old", "birch", at("03-01"), lost=at("04-01"))
    w.deal("later", "birch", at("12-28"), amount=None)
    r = w.report()
    assert [d.key for d in r.deals] == ["d1", "later"] and str(r.won) == "1"
    w = credited()
    w.conn.execute("UPDATE email_sends SET at = ?", (at("09-01"),))
    _event(w, at("09-09"))
    assert str(w.report().new_deals) == "1"


def test_a_second_yes_counts_even_when_the_first_was_taken_back() -> None:
    w = credited()
    w.conn.execute("DELETE FROM outreach_log")
    w.log(ANA, "interested", at("11-20"))
    w.log(ANA, "not_interested", at("11-25"))
    w.log(ANA, "interested", at("12-05"), channel="phone")
    assert str(w.report().new_deals) == "1"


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


def test_a_stale_crm_copy_or_unread_answers_make_the_count_at_least_and_never_zero() -> None:
    w = credited()
    w.read = datetime(2026, 12, 25, tzinfo=UTC)
    r = w.report()
    assert str(r.new_deals) == "At least 1" and r.new_deals.why == "the CRM was last read on December 25, 2026"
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


def test_a_yes_from_before_the_listing_may_hide_a_later_one() -> None:
    w = quiet()
    w.conn.execute("UPDATE email_sends SET at = ?", (at("11-01"),))
    _event(w, at("12-01"))
    r = w.report()
    assert str(r.revived) == "Not measured" and "1 listed deal had a yes before being listed" in r.revived.why


def test_a_deal_already_counted_as_new_is_not_revived_too() -> None:
    w = credited()
    w.listed("d1", at("12-09"))
    w.log(ANA, "interested", at("12-12"), channel="phone")
    r = w.report()
    assert (str(r.new_deals), str(r.won), str(r.revived)) == ("1", "1", "0")


def test_interest_in_a_deal_that_has_not_moved_is_said() -> None:
    w = quiet()
    _only(w, stage="demo")
    assert w.report().left_out == ["1 quiet or lost deal where someone is interested again, but the deal hasn't moved"]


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
    w.run("u1", kind="undo")
    w.wrote("4", at("12-06"), run="u1")
    w.run("o1", tenant="other")
    w.wrote("5", at("12-06"), run="o1", tenant="other")
    w.run("sf", crm="salesforce")
    w.wrote("6", at("12-06"), run="sf", crm="salesforce")
    r = w.report()
    assert (str(r.fixed), r.changes) == ("2", "0 duplicates merged, 2 blanks filled, 1 value corrected")
    w.wrote("7", at("12-06"), status="sending")
    assert str(w.report().fixed) == "At least 2"


def test_only_a_merge_that_was_checked_is_a_fixed_record() -> None:
    w = World()
    w.writeback()
    w.run()
    w.wrote("keep", at("12-05"))
    w.merged("9", at("12-05"))
    w.merged("8", at("11-05"))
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
    assert w.report().fixed.why == "CSV files are read, never changed"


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
        "No clear winner: “Statement subject”",
        "Early lead, not proven: “Question subject”",
        "Dropped: too many bounces, complaints or opt-outs for “Question subject”"}  # fmt: skip
    assert (str(r.winners), r.running, len(r.tests)) == ("2", 1, 5)
    assert said["Winner: “Question subject”"].detail == (
        "30 positive replies from 1,200 delivered, against 12 from 1,200 for “Statement subject”")
    assert said["Winner: “Statement subject”"].detail.startswith("30 positive replies")
    assert "nobody has checked them" in said["Early lead, not proven: “Question subject”"].detail
    page = monthly.to_html(r, "Acme")
    assert "Tests still running: 1." in page and "And 2 more tests" in page and page.index("Winner: ") < page.index("No clear")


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
    ([], "$0"), ([None], "no amount in the CRM"), ([0], "no amount in the CRM"), ([1200, 300], "$1,500"),
    ([1200, -300], "$1,200, and 1 with no amount in the CRM")])  # fmt: skip
def test_money_is_the_crms_own_and_blank_amounts_are_named(amounts: list[int | None], said: str) -> None:
    assert monthly.money(monthly.Deal(str(n), "x", a, "open") for n, a in enumerate(amounts)) == said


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
