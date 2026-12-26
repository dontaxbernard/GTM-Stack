"""Every date a person reads is their own computer's day, wherever it is printed. Late in the afternoon in California UTC
is already on the next day, so each test here uses a time when the two differ."""

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from gtm_stack import copilot
from gtm_stack import crm_writeback as wb
from gtm_stack.core import days
from gtm_stack.crm_writeback import cleanup, desk, twins
from gtm_stack.data import warehouse
from gtm_stack.revenue import find
from tests.cli import test_crm_watch as watched
from tests.cli import test_lead_check as leads
from tests.cli import test_missed_revenue as missed
from tests.cli import test_slipping as slips
from tests.crm_writeback import manager
from tests.crm_writeback import test_review as reviews
from tests.outbound.test_buy_gate import lead, proof
from tests.revenue import test_revenue as revenue

EVENING = "2026-11-02T01:30:00Z"  # 5:30 PM on November 1 in California

pytestmark = pytest.mark.usefixtures("los_angeles")


def test_our_own_times_are_the_local_day() -> None:
    assert days.stamped(EVENING) == days.local_day(datetime(2026, 11, 2, 1, 30, tzinfo=UTC)) == "2026-11-01"
    assert days.stamped("2026-11-02T00:00:00.000Z") == "2026-11-01"  # a time we wrote down is never a date with no time


def test_a_crm_date_with_no_time_keeps_its_day() -> None:
    assert days.crm_day(EVENING) == date(2026, 11, 1)
    assert days.crm_day("2027-01-01T00:00:00Z") == date(2027, 1, 1)
    assert [days.shown(at) for at in (EVENING, "2026-11-02T00:00:00Z", "2026-11-02")] == ["2026-11-01", "2026-11-02", "2026-11-02"]


@pytest.mark.parametrize("text", [None, "", "soon", "0001-01-01T05:00:00Z", "9999-12-31T00:00:00Z"])
def test_a_date_that_cannot_be_used_is_no_date_and_prints_as_it_came(text: str | None) -> None:
    assert days.crm_day(text) is None
    assert days.shown(text or "") == (text or "")[:10]


def test_the_missed_revenue_list_gives_local_days() -> None:
    rows = find(revenue.tables([revenue.deal(1, last_activity_at="2026-10-02T01:30:00Z", expected_close_at=EVENING),
                                revenue.deal(2, last_activity_at=None, created_at="2026-09-02T01:30:00Z"),
                                revenue.lost(3, closed_at="2026-08-02T01:30:00Z")],
                               [revenue.lead(4, created_at="2026-11-12T01:30:00Z")]), now=revenue.NOW).rows  # fmt: skip
    why = {r.record_id: r.why for r in rows}
    assert why["d1"] == "nothing logged since 2026-10-01; it was expected to close on 2026-11-01"
    assert why["d2"] == "nothing logged on it since it was created on 2026-09-01"
    assert why["d3"].startswith("lost on 2026-08-01")
    assert why["p4"].startswith("came in on 2026-11-11,")


def test_missed_revenue_says_the_local_day_the_crm_was_read(tmp_path: Path) -> None:
    missed.read(tmp_path, "hubspot", missed.hubspot())
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    with conn:
        conn.execute("UPDATE crm_reads SET at = ?", (EVENING,))
    conn.close()
    assert "hubspot, as read on 2026-11-01" in missed.run(tmp_path, now=datetime(2026, 11, 3, tzinfo=UTC))[1]
    code, said = missed.run(tmp_path, now=datetime(2026, 11, 20, tzinfo=UTC))
    assert code == 1 and "last read on 2026-11-01, so" in said


def test_a_new_problem_is_dated_the_local_day_it_was_found(tmp_path: Path) -> None:
    first, evening = datetime(2027, 1, 4, 9, tzinfo=UTC), datetime(2027, 1, 6, 1, 30, tzinfo=UTC)
    watched.synced(tmp_path, [watched.company(1)], first)
    assert watched.check(tmp_path, "hubspot", now=first)[0] == 0
    watched.synced(tmp_path, [watched.company(1), watched.company(2, owner=None), watched.company(3, "Firm1")], evening)
    assert watched.check(tmp_path, "hubspot", now=evening)[0] == 0
    assert {r["record_id"]: r["found_on"] for r in watched.listed(tmp_path, "hubspot")} == {
        "hubspot:2": "2027-01-05", "hubspot:3": "2027-01-05"}  # fmt: skip


def test_an_approval_is_dated_the_local_day_it_was_given(tmp_path: Path) -> None:
    office = reviews.Office(tmp_path)
    page = office.ask()
    office.hear(manager.answer(page))
    with office.conn:
        office.conn.execute("UPDATE reviews SET answered_at = ?", (EVENING,))
    with pytest.raises(wb.WritebackError, match=r"Ana Ruiz already approved this, on 2026-11-01$"):
        office.ask()
    office.no("Ana Ruiz already answered this, on 2026-11-01$", manager.answer(page))
    office.conn.close()


def test_a_deal_in_a_merge_closes_on_the_local_day() -> None:
    for at, day in ((EVENING, "2026-11-01"), ("2026-11-02T00:00:00Z", "2026-11-02"), ("2026-11-02", "2026-11-02")):
        s = cleanup.Snapshot({"dealname": "Site", "closedate": at}, {})
        assert f"closes {day}, id 5" in desk._about(s, "opportunities", "5", {})
        one = twins._deal_of("5", s.values, twins.LOOKS["hubspot", "opportunities"], "", lambda _: ("", ""), "opportunities")
        assert one.about.endswith(f"closes {day}")
    assert "closes not set, id 5" in desk._about(cleanup.Snapshot({"dealname": "Site"}, {}), "opportunities", "5", {})


def test_the_copilot_gives_local_days() -> None:
    deal = {"account_id": "a1", "amount": None, "stage": None, "created_at": EVENING, "closed_at": EVENING, "loss_reason": None}
    corpus = copilot.build_corpus({
        "accounts": [{"account_id": "a1", "segment_id": "s1", "name": "Birch"}], "contacts": [],
        "signals": [{"signal_id": "s1", "account_id": "a1", "kind": "hiring", "strength": 3, "seen_at": EVENING}],
        "touches": [{"touch_id": "t1", "account_id": "a1", "contact_id": "c1", "sequence_step": 1, "at": EVENING}],
        "opportunities": [deal | {"opp_id": f"o{i}", "outcome": o} for i, o in enumerate(("won", "lost", None))],
    }, [], now=datetime(2026, 11, 3, tzinfo=UTC))  # fmt: skip
    assert len(corpus.docs) == 5 and all("2026-11-01." in d.text for d in corpus.docs)


def test_today_is_the_local_day(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """45 days after the last invoice, and 30 after a lead was checked, are still in time that evening."""
    bills = slips.invoices(tmp_path)
    assert slips.run(tmp_path / "out", bills, now=datetime(2027, 2, 4, 1, 30, tzinfo=UTC))[0] == 0
    code, said = slips.run(tmp_path / "out", bills, now=datetime(2027, 2, 4, 20, tzinfo=UTC))
    assert code == 1 and "the last invoice in the files is from 2026-12-20" in said
    argv = leads.files(tmp_path, [lead(0)], [proof(lead(0), **{"Checked On": "2026-12-20"})])
    for now, ready in ((datetime(2027, 1, 20, 1, 30, tzinfo=UTC), 1), (datetime(2027, 1, 20, 20, tzinfo=UTC), 0)):
        monkeypatch.setattr(leads, "NOW", now)
        assert f"1 leads: {ready} ready to buy" in leads.run(tmp_path, *argv)[1]
