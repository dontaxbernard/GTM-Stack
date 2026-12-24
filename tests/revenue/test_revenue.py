"""The missed revenue list's rules, on made-up companies. Each kind of row that must not be called as it stands is
planted 5 times among good ones, and every one has to be left out or marked to check first."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from gtm_stack import crm, revenue
from gtm_stack.cli import missed_revenue
from gtm_stack.revenue import LOST, NEW_LEAD, QUIET, UNREADABLE, Rules, dead_end, find, worked

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
N = 5
Tables = dict[str, list[dict[str, Any]]]


def ago(days: float) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def company(i: Any, **kw: Any) -> dict[str, Any]:
    return {"account_id": f"c{i}", "name": f"Company Number {i} {'abcdefghij'[int(i) % 10] * 6}", "domain": f"c{i}.example",
            "source_ids": "{}"} | kw  # fmt: skip


def deal(i: Any, **kw: Any) -> dict[str, Any]:
    return {"opp_id": f"d{i}", "account_id": f"c{i}", "stage": "Proposal", "outcome": None, "amount": 1000 + int(i),
            "created_at": ago(200), "closed_at": None, "last_activity_at": ago(60)} | kw  # fmt: skip


def lost(i: Any, **kw: Any) -> dict[str, Any]:
    return deal(i, **{"outcome": "lost", "closed_at": ago(120), "last_activity_at": ago(121), "loss_reason": "Price"} | kw)


def lead(i: Any, **kw: Any) -> dict[str, Any]:
    return {"lead_id": f"p{i}", "account_id": f"c{i}", "status": "New", "created_at": ago(20), "email_hash": f"e{i}",
            "phone_ids": f"t{i}", "page_ids": "", "do_not_call": 0, "email_opt_out": 0, "moved_on": 0} | kw  # fmt: skip


def tables(deals: list[dict[str, Any]] | None = None, leads: list[dict[str, Any]] | None = None,
           companies: list[dict[str, Any]] | None = None, contacts: list[dict[str, Any]] | None = None) -> Tables:  # fmt: skip
    """With a deal and a lead someone did follow up with, so activity is known to be logged here."""
    rows = [*(deals or []), deal(900, last_activity_at=ago(1))]
    people = [*(leads or []), lead(901, last_activity_at=ago(1))]
    listed = companies or []
    named = {c["account_id"] for c in listed}
    listed = listed + [company(a[1:]) for a in dict.fromkeys(r["account_id"] for r in (*rows, *people))
                       if a and a not in named]  # fmt: skip
    return {"accounts": listed, "contacts": contacts or [], "opportunities": rows, "leads": people}


def test_the_marker_for_a_date_that_cant_be_read_is_the_imports() -> None:
    assert UNREADABLE == crm.UNREADABLE


def test_it_finds_each_kind_and_says_why_with_the_crms_own_amounts() -> None:
    found = find(tables([deal(1, currency="USD", owner_id="hubspot:owner:7", expected_close_at=ago(10)),
                         deal(2, last_activity_at=None, amount=None, currency="USD"),
                         lost(3, currency="USD", amount=9000), lost(4, loss_reason=None, currency="EUR"),
                         deal(5, amount=0), lost(6, account_id="c3", closed_at=ago(300), amount=70_000)],
                        [lead(7), lead(8, account_id="c7", created_at=ago(30)), lead(9, email_opt_out=1)]), now=NOW)  # fmt: skip
    rows = {r.record_id: r for r in found.rows}
    assert not any(r.check for r in found.rows)
    # Dearest first within the currency most used, then the other currency, then those with no value, newest first.
    assert [r.record_id for r in found.rows] == ["d3", "d1", "d4", "d5", "d2", "p7", "p9"]
    d1 = rows["d1"]
    assert (d1.kind, d1.company, d1.amount, d1.currency, d1.days, d1.owner_id) == (
        QUIET, "Company Number 1 bbbbbb", 1001, "USD", 60, "hubspot:owner:7")
    assert d1.why == f"nothing logged since {ago(60)[:10]}; it was expected to close on {ago(10)[:10]}"
    assert rows["d2"].why == f"nothing logged on it since it was created on {ago(200)[:10]}"
    assert rows["d3"].why == f"lost on {ago(120)[:10]}: Price; 1 earlier lost deal(s) there"
    assert rows["d4"].why == f"lost on {ago(120)[:10]}, no reason given"
    assert rows["d5"].amount is None  # a zero is no value
    assert rows["p7"].why == f"came in on {ago(20)[:10]}, and nothing has been logged since; 1 more there like this"
    assert (rows["p7"].reach, rows["p9"].reach, rows["p7"].amount) == (("phone", "email"), ("phone",), None)
    assert found.value(QUIET) == {"USD": 1001} and found.value(LOST) == {"USD": 9000, "EUR": 1004}
    assert found.value(NEW_LEAD) == {}
    assert dict(found.left_out) == {(QUIET, "new, or talked to lately"): 1, (NEW_LEAD, "followed up with"): 1,
                                    (LOST, "an earlier lost deal at a company with a later one"): 1,
                                    (NEW_LEAD, revenue.AGAIN): 1}  # fmt: skip


def test_an_owner_missing_on_the_deal_comes_from_its_company() -> None:
    found = find(tables([deal(1)], companies=[company(1, owner_id="x:owner:3", name="", domain="birch.example")]), now=NOW)
    assert (found.rows[0].owner_id, found.rows[0].company) == ("x:owner:3", "birch.example")
    assert find(tables([deal(1, account_id="")]), now=NOW).rows[0].company == ""


# What is wrong with the row -> how to make the tables for planted row i.
OUT: dict[str, Any] = {
    "quiet, talked to last week": lambda i: tables([deal(i, last_activity_at=ago(7))]),
    "quiet, created last week": lambda i: tables([deal(i, created_at=ago(7), last_activity_at=None)]),
    "quiet, a call is booked": lambda i: tables([deal(i, next_activity_at=ago(-3))]),
    "quiet, a task is open": lambda i: tables([deal(i, has_open_task=1)]),
    "quiet, untouched for two years": lambda i: tables([deal(i, created_at=ago(900), last_activity_at=ago(730))]),
    "quiet, a test company": lambda i: tables([deal(i)], companies=[company(i, name="Test Company")]),
    "quiet, everyone asked to stop": lambda i: tables([deal(i)], [lead(i, email_hash="stop")]),
    "lost last month": lambda i: tables([lost(i, closed_at=ago(30))]),
    "lost two years ago": lambda i: tables([lost(i, closed_at=ago(730))]),
    "lost, they went out of business": lambda i: tables([lost(i, loss_reason="Went out of business")]),
    "lost, but they bought since": lambda i: tables([lost(i), deal(i + 50, account_id=f"c{i}", outcome="won",
                                                                   closed_at=ago(20))]),
    "lost, they bought on a day nobody wrote down": lambda i: tables([
        lost(i), deal(i + 50, account_id=f"c{i}", outcome="won", closed_at=""),
        deal(i + 60, account_id=f"c{i}", outcome="won", closed_at=ago(400))]),
    "lost, another deal is open": lambda i: tables([lost(i), deal(i + 50, account_id=f"c{i}")]),
    "lost, being talked to": lambda i: tables([lost(i, last_activity_at=ago(5))]),
    "lost, a test company": lambda i: tables([lost(i)], companies=[company(i, name="Demo Account")]),
    "lost, everyone asked to stop": lambda i: tables([lost(i)], [lead(i, phone_ids="stop", email_hash=None)]),
    "lead, someone called": lambda i: tables(None, [lead(i, last_activity_at=ago(3))]),
    "lead, someone logged something on an unreadable day": lambda i: tables(None, [lead(i, last_activity_at=UNREADABLE)]),
    "lead, a call is booked": lambda i: tables(None, [lead(i, next_activity_at=ago(-3))]),
    "lead, we emailed": lambda i: tables(None, [lead(i, email_hash="wrote")]),
    "lead, status says worked": lambda i: tables(None, [lead(i, status="ATTEMPTED_TO_CONTACT")]),
    "lead, status rules it out": lambda i: tables(None, [lead(i, status="Junk")]),
    "lead, a competitor": lambda i: tables(None, [lead(i, status="Competitor")]),
    "lead, already a customer": lambda i: tables(None, [lead(i, moved_on=1)]),
    "lead, the company has a deal": lambda i: tables([deal(i, last_activity_at=ago(1))], [lead(i)]),
    "lead, asked by email to stop": lambda i: tables(None, [lead(i, email_hash="stop")]),
    "lead, asked by phone to stop": lambda i: tables(None, [lead(i, phone_ids=f"t{i},stop")]),
    "lead, asked on LinkedIn to stop": lambda i: tables(None, [lead(i, page_ids="stop")]),
    "lead, no way left to reach them": lambda i: tables(None, [lead(i, do_not_call=1, email_opt_out=1)]),
    "lead, a test company": lambda i: tables(None, [lead(i, company="Test Company")]),
    "lead, came in today": lambda i: tables(None, [lead(i, created_at=ago(0.5))]),
    "lead, came in two years ago": lambda i: tables(None, [lead(i, created_at=ago(730))]),
    "lead, a contact at a company with a deal": lambda i: tables(
        [deal(i, last_activity_at=ago(1))], [lead(i, account_id="")],
        contacts=[{"contact_id": "k", "account_id": f"c{i}", "email_hash": f"e{i}"}]),
}  # fmt: skip
CHECK: dict[str, Any] = {
    "quiet, an unreadable date": lambda i: tables([deal(i, last_activity_at=UNREADABLE)]),
    "quiet, an unreadable next date": lambda i: tables([deal(i, next_activity_at=UNREADABLE)]),
    "quiet, no dates at all": lambda i: tables([deal(i, created_at="", last_activity_at=None)]),
    "quiet, the company was talked to": lambda i: tables([deal(i)], companies=[company(i, last_activity_at=ago(5))]),
    "quiet, the company has a meeting": lambda i: tables([deal(i)], companies=[company(i, last_activity_at=ago(-5))]),
    "quiet, we wrote to someone there": lambda i: tables([deal(i)], contacts=[
        {"contact_id": "k", "account_id": f"c{i}", "email_hash": "wrote"}]),
    "quiet, they bought since": lambda i: tables([deal(i), deal(i + 50, account_id=f"c{i}", outcome="won",
                                                              closed_at=ago(100), last_activity_at=ago(100))]),
    "quiet, a negative amount": lambda i: tables([deal(i, amount=-5)]),
    "lost, no close date": lambda i: tables([lost(i, closed_at="")]),
    "lost, an unreadable date": lambda i: tables([lost(i, last_activity_at=UNREADABLE)]),
    "lost, closed before it was created": lambda i: tables([lost(i, created_at=ago(100))]),
    "lost, the company was talked to": lambda i: tables([lost(i)], companies=[company(i, last_activity_at=ago(5))]),
    "lost, a twin company has a deal": lambda i: tables(
        [lost(i), deal(i + 50, last_activity_at=ago(1))],
        companies=[company(i, name="Birch Labs"), company(i + 50, name="Birch Labs")]),
    "lead, a company of that name bought": lambda i: tables(
        [deal(i + 50, outcome="won", closed_at=ago(200))], [lead(i, account_id="", company="Birch Labs, Inc.")],
        companies=[company(i + 50, name="Birch Labs")]),
    "lead, the company was talked to since": lambda i: tables(None, [lead(i)],
                                                              companies=[company(i, last_activity_at=ago(5))]),
}  # fmt: skip


@pytest.mark.parametrize("kind", [*OUT, *CHECK])
def test_every_planted_wrong_row_is_caught(kind: str) -> None:
    caught = 0
    for i in range(1, N + 1):
        made = (OUT | CHECK)[kind](i)
        found = find(made, now=NOW, contacted={"wrote": ago(4)}, stopped={"stop"})
        mine = [r for r in found.rows if r.record_id in (f"d{i}", f"p{i}")
                and not (r.kind == QUIET and kind.startswith("lost"))]  # fmt: skip
        caught += (not mine) if kind in OUT else [bool(r.check) for r in mine] == [True]
        assert sum(found.left_out.values()) + len(found.rows) == sum(
            d["outcome"] != "won" for d in made["opportunities"]) + len(made["leads"])
    assert caught == N


def test_the_readme_says_how_many_are_caught() -> None:
    n = N * len(OUT | CHECK)
    text = (missed_revenue.ROOT / "README.md").read_text(encoding="utf-8")
    assert f"- {n} of {n} planted wrong rows" in text and f"({len(OUT | CHECK)} kinds, {N} of each" in text


def test_silence_proves_nothing_when_no_activity_was_exported() -> None:
    bare = tables([deal(1, last_activity_at=None), deal(2, last_activity_at=None, expected_close_at=ago(40))], [lead(3)])
    for t in ("opportunities", "leads"):
        bare[t] = bare[t][:-1]
    rows = {r.record_id: r.check for r in find(bare, now=NOW).rows}
    assert rows == {"d1": ("no deal here has an activity date, so someone may have talked to them",), "d2": (),
                    "p3": ("nobody here has an activity date, so someone may have talked to them",)}  # fmt: skip


def test_approved_merges_and_safe_duplicates_are_one_company() -> None:
    copies = [company(1, name="Birch Labs"), company(2, name="Birch Labs Inc", domain="www.c1.example"),
              company(3, merged_into="c1")]  # fmt: skip
    for twin in ("c2", "c3"):
        found = find(tables([lost(1), deal(5, account_id=twin, last_activity_at=ago(1))], companies=copies), now=NOW)
        assert found.rows == [] and found.left_out[LOST, "the company has an open deal"] == 1
    kept = find(tables([lost(1)], companies=[company(1, merged_into="gone")]), now=NOW)  # merged into one not read
    assert [r.record_id for r in kept.rows] == ["d1"]


def test_one_person_on_two_records_is_judged_by_both() -> None:
    twice = [lead(1), lead(2, email_hash="e1", account_id="", status="Contacted")]
    assert find(tables(None, twice), now=NOW).rows == []
    by_phone = [lead(1, email_hash=None), lead(2, phone_ids="t1", account_id="", last_activity_at=ago(3))]
    assert find(tables(None, by_phone), now=NOW).rows == []
    office = [lead(1, phone_ids="desk"), lead(2, phone_ids="desk", last_activity_at=ago(3))]  # two people, one number
    assert [r.record_id for r in find(tables(None, office), now=NOW).rows] == ["p1"]
    waiting = [lead(1), lead(2, email_hash="e1", account_id="c2", created_at=ago(40))]
    found = find(tables(None, waiting), now=NOW)
    assert [r.record_id for r in found.rows] == ["p1"] and found.left_out[NEW_LEAD, revenue.AGAIN] == 1


def test_one_person_who_asked_to_stop_does_not_stop_the_rest_of_the_company() -> None:
    people = [lead(1, email_hash="stop"), lead(2, account_id="c1", email_hash=None)]
    assert [r.kind for r in find(tables([deal(1)], people), now=NOW, stopped={"stop"}).rows] == [QUIET]


def test_rows_deleted_in_the_crm_count_for_nothing() -> None:
    gone = {"deleted_in_crm_at": ago(1)}
    found = find(tables([deal(1, **gone), lost(2), deal(3, account_id="c2", **gone)], [lead(4, **gone)]), now=NOW)
    assert [r.record_id for r in found.rows] == ["d2"] and sum(found.left_out.values()) == 2


@pytest.mark.parametrize("bad", [{"quiet": 0}, {"lost_after": -1}, {"lead_after": 0}, {"oldest": 20}, {"quiet": 540},
                                 {"oldest": 40_000}])  # fmt: skip
def test_rules_that_make_no_sense_are_refused(bad: dict[str, int]) -> None:
    with pytest.raises(ValueError, match="at least 1 and below the oldest"):
        Rules(**bad)


@pytest.mark.parametrize(("text", "dead"), [
    ("Un-qualified", True), ("NOT_A_FIT", True), ("No longer in business", True), ("Don\u2019t call", True),
    ("No need", True), ("No need this year", False), ("Not interested right now", False), ("Not interested", True),
    ("Never called back", False), ("Chose another vendor", False), ("Competitor", False), ("Bad timing", False),
    ("", False), (None, False),
])  # fmt: skip
def test_reasons_that_rule_out_a_call(text: str | None, dead: bool) -> None:
    assert dead_end(text) is dead


@pytest.mark.parametrize(("text", "done"), [
    ("Open - Not Contacted", False), ("Not yet contacted", False), ("To be called", False), ("New", False),
    ("Working - Contacted", True), ("Left voicemail", True), ("IN_PROGRESS", True), ("No answer", True), (None, False),
])  # fmt: skip
def test_statuses_that_say_someone_followed_up(text: str | None, done: bool) -> None:
    assert worked(text) is done
