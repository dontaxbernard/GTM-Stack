"""What is new since the last check: planted problems, the records that must not be blamed, and changes too big to be
ordinary. Random cases are in `test_watch_stress.py`."""

import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from gtm_stack.quality import new_problems as watch
from gtm_stack.quality import review_lists

NOW = datetime(2027, 1, 4, 9, tzinfo=UTC)
Row = dict[str, Any]


def acc(n: int, name: str = "", domain: str | None = None, **over: Any) -> Row:
    return {"account_id": f"hubspot:{n}", "name": name or f"Firm{n}", "domain": f"firm{n}.test" if domain is None else domain,
            "segment_id": "industry=x", "region": "US", "employees": 5, "owner_id": "o", "source_ids": '{"crm": "x"}',
            "merged_into": None} | over


def person(n: int, account: int, address: int) -> Row:
    return {"contact_id": f"hubspot:{n}", "account_id": f"hubspot:{account}", "email_hash": f"{address:064x}"}


def deal(n: int, account: int, amount: int | None = 100, **over: Any) -> Row:
    return {"opp_id": f"hubspot:{n}", "account_id": f"hubspot:{account}", "amount": amount, "stage": "Open", "outcome": None,
            "created_at": "2026-12-01T00:00:00Z", "closed_at": None} | over


class Checks:
    """One CRM, checked a day apart."""

    def __init__(self) -> None:
        self.state: watch.State | None = None
        self.now = NOW - timedelta(days=1)

    def look(self, accounts: Sequence[Row], contacts: Sequence[Row] = (), deals: Sequence[Row] = ()) -> list[tuple[object, ...]]:
        """The lines for today only."""
        self.now += timedelta(days=1)
        found = watch.duplicates(accounts)
        today = watch.scan(accounts, contacts, deals, found, self.now)
        last = watch.carry(self.state, today) if self.state else None
        self.state = watch.compare(last, today, now=self.now, data_at="", rules_id="")
        people, money, _ = review_lists.links(accounts, contacts, deals)
        return watch.rows(self.state, today, watch.since(self.now, 0), accounts=accounts, found=found, people=people,
                          money=money)

    def tally(self) -> tuple[int, int, int]:
        assert self.state is not None
        t = self.state["history"][self.now.strftime("%Y-%m-%d")]
        new, fixed, gone = (sum(t[k].values()) for k in ("new", "fixed", "gone"))
        return new, fixed, gone


CLEAN = [acc(n) for n in range(1, 11)]
PEOPLE = [person(1, 1, 1), person(2, 2, 2)]
DEALS = [deal(1, 1, 100), deal(2, 2, 200)]
# (what someone did to the CRM, the companies, contacts and deals after it, the record to name, the words to say)
PLANTED: list[tuple[str, list[Row], list[Row], list[Row], str, str]] = [
    ("typed a company in again", [*CLEAN, acc(11, "Firm1 Inc", "firm1.test")], PEOPLE, DEALS, "hubspot:11",
     "may be the same company as hubspot:1 Firm1 (same name and same domain)"),
    ("added it under a subdomain", [*CLEAN, acc(11, "Firm1", "eu.firm1.test")], PEOPLE, DEALS, "hubspot:11", "subdomain"),
    ("added it under another website", [*CLEAN, acc(11, "Firm1", "firm1-hq.test")], PEOPLE, DEALS, "hubspot:11", "different domains"),
    ("added it with no website", [*CLEAN, acc(11, "Firm1", "gmail.com")], PEOPLE, DEALS, "hubspot:11", "no usable domain"),
    ("added a company with no owner", [*CLEAN, acc(11, owner_id=None)], PEOPLE, DEALS, "hubspot:11", "missing owner"),
    ("cleared an owner", [acc(1, owner_id=""), *CLEAN[1:]], PEOPLE, DEALS, "hubspot:1", "missing owner (it was filled in before)"),
    ("cleared a website", [acc(1, domain=""), *CLEAN[1:]], PEOPLE, DEALS, "hubspot:1", "missing website domain (it was filled in before)"),
    ("saved a practice company", [*CLEAN, acc(11, "Test Company 3")], PEOPLE, DEALS, "hubspot:11", "looks like a test record"),
    ("typed a size below zero", [acc(1, employees=-4), *CLEAN[1:]], PEOPLE, DEALS, "hubspot:1", "below zero"),
    ("added a person again", CLEAN, [*PEOPLE, person(3, 3, 1)], DEALS, "hubspot:3", "the same address as another contact"),
    ("added a person at no company", CLEAN, [*PEOPLE, person(3, 99, 3)], DEALS, "hubspot:3", "not linked to a company"),
    ("entered a deal twice", CLEAN, PEOPLE, [*DEALS, deal(3, 1, 100)], "hubspot:3", "create date as another deal"),
    ("won a deal with no amount", CLEAN, PEOPLE, [*DEALS, deal(3, 1, None, outcome="won")], "hubspot:3", "won, but it has no amount"),
    ("dated a deal in the future", CLEAN, PEOPLE, [*DEALS, deal(3, 1, created_at="2030-01-01T00:00:00Z")], "hubspot:3", "hasn't come yet"),
]  # fmt: skip


@pytest.mark.parametrize("plant", PLANTED, ids=[p[0] for p in PLANTED])
def test_each_planted_problem_is_new_once_and_named_and_then_fixed(plant: tuple[Any, ...]) -> None:
    _, accounts, contacts, deals, record, words = plant
    c = Checks()
    assert c.look(CLEAN, PEOPLE, DEALS) == [] and c.state is not None and watch.count(c.state) == 0
    [line] = c.look(accounts, contacts, deals)
    assert (line[0], line[2]) == ("2027-01-05", record) and words in str(line[-1]) and c.tally() == (1, 0, 0)
    assert c.look(accounts, contacts, deals) == [] and c.tally() == (0, 0, 0) and watch.count(c.state) == 1
    assert c.look(CLEAN, PEOPLE, DEALS) == [] and c.tally() in {(0, 1, 0), (0, 0, 1)} and watch.count(c.state) == 0


def test_what_the_first_check_finds_is_open_and_never_new() -> None:
    c = Checks()
    messy = [*CLEAN, acc(11, "Firm1", "firm1.test"), acc(12, owner_id=None)]
    assert c.look(messy) == [] and c.state is not None and watch.count(c.state) == 2
    assert watch.fresh(c.state, "2000") == ([], []) and c.state["history"] == {}
    assert c.look(messy) == [] and c.tally() == (0, 0, 0)


def test_the_record_to_keep_can_change_without_a_new_problem() -> None:
    """Moving contacts from one record of a pair to the other turns the merge list's suggestion round."""
    pair = [*CLEAN, acc(11, "Firm1", "firm1.test")]
    c = Checks()
    c.look(pair, [person(1, 1, 1)])
    assert c.look(pair, [person(1, 11, 1), person(2, 11, 2)]) == [] and c.tally() == (0, 0, 0)


def test_a_match_that_hangs_on_which_record_is_kept_does_not_come_and_go() -> None:
    """Found by the stress run: names are compared across websites for one record per website, so moving a contact added
    or dropped a match."""
    three = [acc(1, "Acme", "acme.test"), acc(2, "Acme Labs", "acme.test"), acc(3, "Acme Labs", "acmelabs.test")]
    c = Checks()
    c.look(three)
    for at in (2, 1, 3, 2):
        assert c.look(three, [person(1, at, 1)]) == [] and c.tally() == (0, 0, 0)


def test_groups_join_split_and_lose_the_record_the_others_joined() -> None:
    a, b = [acc(1, "Alder", "alder.test"), acc(2, "Alder", "alder.test")], [acc(3, "Birch", "birch.test"), acc(4, "Birch", "birch.test")]
    c = Checks()
    c.look([a[0], *b])
    c.look([*a, *b])
    assert c.tally() == (1, 0, 0)
    joined = [*a, acc(3, "Alder", "alder.test"), acc(4, "Alder", "alder.test")]
    [line] = c.look(joined)  # two groups became one: one new link, not two new duplicates
    assert line[2] == "hubspot:3" and c.tally() == (1, 0, 0)
    assert c.look(joined[1:]) == [] and c.tally() == (0, 1, 0)  # the oldest was merged away: nothing else is new
    assert c.state is not None and [list(g.values()).count(None) for g in c.state["groups"]] == [1]
    assert c.look([joined[1], *b]) == [] and c.tally() == (0, 1, 0)  # and the two groups are apart again


def test_a_whole_group_can_go_at_once() -> None:
    c = Checks()
    c.look([*CLEAN, acc(11, "Alder", "alder.test"), acc(12, "Alder", "alder.test")])
    assert c.look(CLEAN) == [] and c.tally() == (0, 0, 1)


def test_the_newer_of_two_people_with_one_address_is_named_whatever_its_id_starts_with() -> None:
    c = Checks()
    c.look(CLEAN, [person(9, 1, 1)])
    [line] = c.look(CLEAN, [person(10, 1, 1), person(9, 1, 1)])
    assert line[2] == "hubspot:10"


def test_twenty_thousand_records_on_one_website_are_no_trouble() -> None:
    """Found by the stress run: this took minutes, because every record looked through all the others."""
    c = Checks()
    c.look(CLEAN)
    start = time.monotonic()
    assert len(c.look([*CLEAN, *(acc(n, "Same", "same.test") for n in range(11, 20_011))])) == 19_999
    assert time.monotonic() - start < 20


def test_a_new_record_is_the_one_named_when_an_older_id_was_there_first() -> None:
    c = Checks()
    c.look([acc(5, "Alder", "alder.test")])
    [line] = c.look([acc(5, "Alder", "alder.test"), acc(2, "Alder", "alder.test")])
    assert line[2] == "hubspot:2" and "may be the same company as hubspot:5" in str(line[-1])


def csv_row(n: int, name: str, **over: Any) -> Row:
    return acc(n, name, f"{name.lower()}.test", **over) | {"account_id": f"csv:leads-row-{n}", "source_ids": f'{{"crm": "csv:leads-row-{n}"}}'}


def test_rows_with_no_id_are_followed_when_the_file_is_sorted_another_way() -> None:
    names = ("Alder", "Birch", "Birch", "Cedar")
    c = Checks()
    c.look([csv_row(n, name, owner_id=None if n == 3 else "o") for n, name in enumerate(names, 2)])
    turned = [csv_row(n, name, owner_id=None if n == 4 else "o") for n, name in enumerate(reversed(names), 2)]
    assert c.look(turned) == [] and c.tally() == (0, 0, 0)
    [line] = c.look([*turned, csv_row(6, "Cedar")])
    assert line[2] == "csv:leads-row-6" and c.tally() == (1, 0, 0)


def test_the_list_is_newest_first_then_the_most_deals() -> None:
    c = Checks()
    c.look(CLEAN)
    c.look([*CLEAN, acc(11, owner_id=None)])
    all_of_it = [*CLEAN, acc(11, owner_id=None), acc(12, region=None, owner_id=None), acc(13, region=None)]
    c.look(all_of_it, [person(1, 12, 1)], [deal(1, 13)])
    assert c.state is not None
    found = watch.duplicates(all_of_it)
    today = watch.scan(all_of_it, [person(1, 12, 1)], [deal(1, 13)], found, c.now)
    people, money, _ = review_lists.links(all_of_it, [person(1, 12, 1)], [deal(1, 13)])
    lines = watch.rows(c.state, today, watch.since(c.now, 7), accounts=all_of_it, found=found, people=people, money=money)
    assert [(x[0], x[2], x[4], x[5]) for x in lines] == [("2027-01-06", "hubspot:13", 0, 1), ("2027-01-06", "hubspot:12", 1, 0),
                                                         ("2027-01-05", "hubspot:11", 0, 0)]
    assert lines[1][-1] == "missing country; missing owner"


def test_a_clock_that_was_ahead_does_not_keep_a_problem_new() -> None:
    c = Checks()
    c.look(CLEAN)
    c.now += timedelta(days=900)
    c.look([*CLEAN, acc(11, "Firm1", "firm1.test", owner_id=None)])
    c.now = NOW
    c.look([*CLEAN, acc(11, "Firm1", "firm1.test", owner_id=None)])
    assert c.state is not None
    assert {d for _, d in watch.fresh(c.state, "")[0]} | {f[3] for f in c.state["open"]} == {"2027-01-05T09:00:00Z"}


def test_only_so_many_days_of_totals_are_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(watch, "HISTORY_DAYS", 2)
    c = Checks()
    for _ in range(5):
        c.look(CLEAN)
    assert c.state is not None and list(c.state["history"]) == ["2027-01-07", "2027-01-08"]


def merged_into(row: Row, other: int) -> Row:
    return row | {"merged_into": f"hubspot:{other}", "owner_id": None}


def test_a_record_someone_merged_is_not_a_problem_any_more() -> None:
    c = Checks()
    twin = acc(11, "Firm1", "firm1.test", owner_id=None)
    c.look([*CLEAN, twin])
    assert c.look([*CLEAN, merged_into(twin, 1)]) == [] and c.tally() == (0, 2, 0)


MANY = [acc(n) for n in range(1, 101)]


@pytest.mark.parametrize(("after", "words"), [
    ([acc(n, owner_id=None if n < 12 else "o") for n in range(1, 101)], "11 of 100 companies lost their owner"),
    (MANY[11:], "11 of 100 companies are not in the copy any more"),
    ([acc(n, "Same", "same.test") if n < 13 else acc(n) for n in range(1, 101)], "11 of 100 companies became duplicates"),
], ids=["a field went blank", "records vanished", "a wrong field for the website"])
def test_a_change_too_big_to_be_ordinary_is_refused_and_one_at_the_limit_is_not(after: list[Row], words: str) -> None:
    c = Checks()
    c.look(MANY)
    assert c.state is not None
    with pytest.raises(watch.Refused) as err:
        watch.check_sudden(c.state, watch.scan(after, [], [], watch.duplicates(after), NOW))
    assert err.value.kind == "sudden_change" and words in str(err.value)
    fewer = [*after[1:], acc(1)] if len(after) == 100 else MANY[10:]
    watch.check_sudden(c.state, watch.scan(fewer, [], [], watch.duplicates(fewer), NOW))


@pytest.mark.parametrize("field", review_lists.LABELS)
def test_losing_any_field_is_refused(field: str) -> None:
    c = Checks()
    c.look(CLEAN)
    after = [a | {field: None} for a in CLEAN]
    assert c.state is not None
    with pytest.raises(watch.Refused, match=f"10 of 10 companies lost their {review_lists.LABELS[field]}"):
        watch.check_sudden(c.state, watch.scan(after, [], [], watch.duplicates(after), NOW))


def test_a_small_crm_or_a_long_new_list_is_not_a_sudden_change() -> None:
    c = Checks()
    c.look(CLEAN)
    assert c.state is not None
    for after in (CLEAN[5:], [*CLEAN, *(acc(n, "New", "new.test", owner_id=None) for n in range(20, 90))]):
        watch.check_sudden(c.state, watch.scan(after, [], [], watch.duplicates(after), NOW))


def test_the_rules_change_with_the_mapping() -> None:
    assert watch.rules("a") == watch.rules("a") != watch.rules("b")
