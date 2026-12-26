"""The slipping customers' rules, on invoices made up for each case."""

from datetime import date, timedelta

import pytest

from gtm_stack.revenue import slipping
from gtm_stack.revenue.invoices import Book, Invoice
from gtm_stack.revenue.slipping import LESS, STOPPED, Found, Rules, Slipping, find

END = date(2026, 12, 20)


def bill(name: str, ago: int, cents: int = 10_000, currency: str = "", id: str = "") -> Invoice:
    return Invoice(name, id, END - timedelta(days=ago), cents, currency)


def every(name: str, gap: int, start: int = 1080, stop: int = 0, cents: int = 10_000, **more: str) -> list[Invoice]:
    return [bill(name, d, cents, **more) for d in range(start, stop - 1, -gap)]


STEADY = every("Steady", 10)  # one who is there to the last day


def run(*bills: list[Invoice], rules: Rules | None = None, unclear: tuple[str, ...] = ()) -> Found:
    return find(Book([*STEADY, *(i for b in bills for i in b)], unclear=set(unclear)), rules)


def only(*bills: list[Invoice], rules: Rules | None = None, unclear: tuple[str, ...] = ()) -> Slipping:
    (row,) = run(*bills, rules=rules, unclear=unclear).rows
    return row


def test_who_stopped_is_worth_what_they_were_billed_in_their_last_12_months() -> None:
    r = only(every("Birch", 30, stop=150), [bill("Birch", 150, -2_500)])
    assert (r.kind, r.customer, r.cents, r.days, r.usual, r.check) == (STOPPED, "Birch", 13 * 10_000 - 2_500, 150, 30, ())
    assert r.why == "no order for 150 days; they usually order every 30 days, and the longest gap before was 30"
    assert r.last == END - timedelta(days=150) and r.year == r.cents


@pytest.mark.parametrize("gap, silent, on", [
    (7, 30, False), (7, 31, True),  # never before 30 days
    (30, 60, False), (30, 61, True),  # twice the usual gap
    (90, 150, False), (90, 151, True),  # or 60 days past it, for who orders seldom
    (1, 30, False), (1, 31, True),
])  # fmt: skip
def test_how_long_a_silence_has_to_be(gap: int, silent: int, on: bool) -> None:
    assert [r.kind for r in run(every("Birch", gap, start=silent + 8 * gap, stop=silent)).rows] == [STOPPED] * on


def test_a_silence_no_longer_than_one_before_is_not_news() -> None:
    before = every("Birch", 30, start=700, stop=400)
    assert run(before, every("Birch", 30, start=250, stop=130)).rows == []
    assert run(before, every("Birch", 30, start=250, stop=160)).rows == []  # nor is one a tenth longer
    assert only(before, every("Birch", 30, start=250, stop=166)).kind == STOPPED
    old = every("Birch", 30, start=1400, stop=1250)  # that long gap was over two years before their last order
    assert only(old, every("Birch", 30, start=1000, stop=130)).kind == STOPPED


def test_a_season_is_not_a_slip() -> None:
    summers = [i for year in (0, 365, 730) for i in every("Farm", 7, start=year + 230, stop=year + 95)]
    assert run(summers).rows == []


def test_the_rules_can_be_changed() -> None:
    weekly = every("Birch", 7, stop=21)
    assert run(weekly).rows == [] and only(weekly, rules=Rules(quiet=14)).kind == STOPPED
    gone = every("Birch", 30, stop=600)
    assert run(gone).left_out[slipping.GONE] == 1 and only(gone, rules=Rules(oldest=700)).kind == STOPPED
    for bad in ((0, 30, 540), (30, 0, 540), (30, 100, 540), (540, 30, 540), (30, 30, 40_000)):
        with pytest.raises(ValueError, match="the days must be"):
            Rules(*bad)


def test_who_buys_less_than_a_year_earlier_is_worth_the_difference() -> None:
    r = only(every("Birch", 10, start=1080, stop=101), every("Birch", 10, start=90, cents=4_000))
    assert (r.kind, r.check) == (LESS, ())
    assert r.cents == 9 * 10_000 - 9 * 4_000 and r.year > r.cents
    assert r.why == ("billed $360 in the last 90 days, against $900 in the same 90 days a year earlier; they usually order "
                     "every 10 days")  # fmt: skip


def test_with_less_than_a_year_and_a_stretch_it_is_against_the_average_before() -> None:
    r = only(every("Birch", 10, start=449, stop=101), every("Birch", 10, start=89, cents=4_000))
    assert r.kind == LESS and "in 90 days on average before" in r.why
    assert r.check and "too little history" in r.check[0]  # two stretches are not enough to know


@pytest.mark.parametrize("now, on", [(7_100, False), (6_900, True)])
def test_less_means_at_least_30_percent(now: int, on: bool) -> None:
    got = run(every("Birch", 10, start=1080, stop=101), every("Birch", 10, start=90, cents=now)).rows
    assert bool(got) == on


def test_one_large_order_last_year_is_not_a_slide() -> None:
    assert run(every("Birch", 10), [bill("Birch", 400, 900_000)]).rows == []


def test_as_low_as_they_have_been_before_is_not_a_slide() -> None:
    low = every("Birch", 10, start=720, stop=600, cents=3_000)
    got = run(every("Birch", 10, start=1080, stop=730), low, every("Birch", 10, start=590, stop=101),
              every("Birch", 10, start=90, cents=4_000))  # fmt: skip
    assert got.rows == [] and got.left_out[slipping.USUAL] == 2


def test_who_has_no_past_to_compare_with_is_left_out_with_why() -> None:
    got = run(every("New", 10, start=200), [bill("Twice", 90), bill("Twice", 40)], every("Free", 30, stop=150),
              [bill("Free", 140, -200_000)])  # fmt: skip
    assert got.rows == []
    assert got.left_out == {slipping.NEW: 1, slipping.FEW: 1, slipping.CREDITS: 1, slipping.USUAL: 1}
    assert (got.customers, got.judged) == (4, 3)


def test_an_order_taken_back_the_same_day_is_no_order() -> None:
    r = only(every("Birch", 30, stop=150), [bill("Birch", 20), bill("Birch", 20, -10_000)])
    assert r.days == 150


def test_who_goes_up_and_down_a_lot_is_to_check_first() -> None:
    swings = [bill("Birch", d, 10_000 if d // 180 % 2 else 20_000) for d in range(1080, 180, -30)]
    r = only(swings, every("Birch", 30, start=150, cents=9_500))
    assert r.kind == LESS and "usual ups and downs" in r.check[0]


def test_three_letters_in_common_are_no_doubt() -> None:
    assert only(every("ABC Dental", 30, stop=150), every("ABC", 30, start=120)).check == ()


def test_only_the_main_currency_is_added_up() -> None:
    r = only(every("Birch", 30, stop=150, currency="USD"), [bill("Birch", 160, 9_000, "EUR")])
    assert (r.cents, r.currency) == (13 * 10_000, "USD")


def test_a_large_order_long_ago_is_no_doubt_about_this_year() -> None:
    assert only(every("Birch", 30, stop=150), [bill("Birch", 900, 9_000_000)]).check == ()
    assert only(every("Birch", 7, stop=150), [bill("Birch", 200, 210_000)]).check == ()  # nor one that is a small part


def test_the_same_name_with_another_ending_from_the_day_they_stopped_is_a_doubt() -> None:
    r = only(every("Birch Inc", 30, stop=150), every("Birch LLC", 30, start=120))
    assert r.customer == "Birch Inc" and "“Birch LLC” may be the same customer" in r.check[0]
    short = only([bill("Birch", d) for d in (400, 390, 380, 370, 360)])  # all of it within two months: not its own twin
    assert short.check == ()


def test_who_moves_to_a_new_account_bit_by_bit_is_to_check_first() -> None:
    r = only(every("Birch Labs", 10, stop=101), every("Birch Labs", 10, start=90, cents=4_000), every("Birch Labs West", 10, start=200))
    assert r.kind == LESS and "“Birch Labs West” may be the same customer" in r.check[0]


@pytest.mark.parametrize("other", ["Birhc Dental Labs", "The Birch Dental Labs", "Birch Dental", "Birch Dental Labs Holdings"])
def test_orders_that_moved_to_a_record_they_already_had_are_a_doubt(other: str) -> None:
    before = every(other, 60)
    r = only(every("Birch Dental Labs", 30, stop=150), before, every(other, 30, start=135))
    assert r.kind == STOPPED and r.check == (f"“{other}” may be the same customer, and has ordered more since this one slipped",)
    r = only(every("Birch Dental Labs", 10, stop=181), every("Birch Dental Labs", 10, start=180, cents=4_000), before,
             every(other, 10, start=180, cents=6_000))  # fmt: skip
    assert r.kind == LESS and "has ordered more since" in r.check[0]
    assert only(every("Birch Dental Labs", 30, stop=150), before).check == ()  # it orders as it always did
    both = run(every("Birch Dental Labs", 30, stop=150), every(other, 60, stop=200)).rows
    assert len(both) == 2 and not any(r.check for r in both)  # it stopped too


def test_a_credit_after_the_last_order_is_taken_off() -> None:
    assert only(every("Birch", 30, stop=150), [bill("Birch", 140, -60_000)]).cents == 70_000


def test_an_invoice_credited_in_full_is_no_order() -> None:
    taken_back = [i for d in (120, 90, 60, 30) for i in (bill("Birch", d), bill("Birch", d - 3, -10_000))]
    r = only(every("Birch", 30, stop=150), taken_back)
    assert (r.kind, r.days, r.cents) == (STOPPED, 150, 130_000)
    assert "take back their order of 2026-11-20; if it was for another one, they ordered then" in r.check[0]
    parts = only(every("Birch", 30, stop=150), [bill("Birch", 20), bill("Birch", 15, -6_000), bill("Birch", 12, -4_000)])
    assert (parts.kind, parts.cents, len(parts.check)) == (STOPPED, 130_000, 1)
    late = [bill("Birch", 120), bill("Birch", 20, -10_000)]  # over 90 days later: it was an order, then less
    assert run(every("Birch", 30, stop=150), late).rows[0].days == 120


def test_who_buys_more_again_is_to_check_first() -> None:
    r = only(every("Birch", 10, stop=280), every("Birch", 10, start=270, stop=100, cents=2_000), every("Birch", 10, start=80, cents=5_000))
    assert r.kind == LESS and r.check == ("they buy more again than a few months ago",)
    r = only(every("Birch", 10, stop=111), every("Birch", 10, start=110, stop=31, cents=2_000), every("Birch", 10, start=30))
    assert r.kind == LESS and r.check == ("they buy more again than a few months ago",)


def test_less_only_because_of_a_credit_is_to_check_first() -> None:
    r = only(every("Birch", 10), [bill("Birch", 15, -45_000)])
    assert r.kind == LESS and r.check == ("without the credits in these days they would not be on the list",)


def test_nobody_in_particular_and_tests_are_no_customers() -> None:
    names = ("Cash Sale", "WALK-IN CUSTOMER", "Misc.", "Test Customer", "Online orders")
    got = run(*(every(n, 30, stop=150) for n in names))
    assert got.rows == [] and got.left_out[slipping.NOT_ONE] == len(names) and got.customers == 6
    assert only(every("Cash Hardware", 30, stop=150)).customer == "Cash Hardware"


def test_one_customer_in_many_spellings_or_under_one_number() -> None:
    assert run(every("Birch Labs", 60, stop=150), every("BIRCH LABS, Inc.", 60, start=120)).rows == []
    assert run(every("Birch Labs", 60, stop=150, id="7"), every("Sable Group", 60, start=120, id="7")).rows == []
    shared = [bill(n, 5, id="9") for n in ("Ash", "Bay", "Cedar", "Dogwood")]  # a number on everyone's is nobody's
    assert only(every("Birch Labs", 30, stop=150, id="9"), shared).customer == "Birch Labs"
    chain = run(every("Ash", 30, stop=150, id="1"), every("Bay", 30, stop=150, id="1"), every("Bay", 30, stop=150, id="2"),
                every("Cedar", 30, id="2"), every("Dogwood", 30, id="3"), every("Cedar", 30, id="3"))  # fmt: skip
    assert chain.customers == 2 and all(r.kind == LESS for r in chain.rows)  # Steady, and the other four as one


def test_a_number_that_stands_for_none_joins_nobody() -> None:
    for none in ("0", "TBD", "N/A", "-"):
        assert only(every("Birch Labs", 30, stop=150, id=none), every("Zed Tools", 30, id=none)).customer == "Birch Labs"


def test_a_credit_is_for_the_invoice_of_its_day_first() -> None:
    r = only(every("Birch", 30, stop=180), [bill("Birch", 150, 50_000), bill("Birch", 150, -10_000)])
    assert (r.days, r.cents, r.check) == (150, 12 * 10_000 + 40_000, ())
    # 180 days ago an invoice was for just this amount, but the credit is for the one of its day.
    r = only(every("Birch", 30, stop=180), [bill("Birch", 170, 30_000), bill("Birch", 170, -10_000)])
    assert "longest gap before was 30" in r.why and r.cents == 12 * 10_000 + 20_000
    r = only(every("Birch", 30, stop=180), [bill("Birch", 170, 30_000), bill("Birch", 160, -10_000)])
    assert r.year == 12 * 10_000 + 20_000 and "longest gap before was 40" in r.why  # and else for one of its amount


def test_two_legal_forms_may_be_two_customers() -> None:
    got = run(every("Birch Inc", 30, stop=150), every("Birch LLC", 30), every("Birch", 30, stop=120))
    assert [(r.customer, bool(r.check)) for r in got.rows] == [("Birch Inc", False), ("Birch", True)]
    assert "different endings" in got.rows[1].check[0]


@pytest.mark.parametrize("bills, says", [
    ([bill("Birch", d) for d in (700, 400, 170)], None),
    ([bill("Birch", d) for d in (500, 400, 300)], "only 3 times"),
    ([bill("Birch", d) for d in (900, 890, 880, 600, 590, 400)], "never ordered at regular times"),
    ([*every("Birch", 30, stop=150), bill("Birch", 160, 9_000_000)], "one invoice of $90,000 is most of this"),
    ([*every("Birch", 30, stop=150), bill("Birch", 160, 9_000, "EUR")], "more than one currency, and this counts only"),
    ([*every("Birch", 30, stop=150, currency="USD"), bill("Birch", 160, 9_000, "EUR")], "and this counts USD"),
])  # fmt: skip
def test_a_doubt_is_said_and_keeps_the_row_out_of_the_totals(bills: list[Invoice], says: str | None) -> None:
    got = run(bills)
    if says is None:
        assert got.rows == []
        return
    (r,) = got.rows
    assert any(says in c for c in r.check) and got.value(STOPPED) == {} and got.ready(STOPPED) == []


def test_a_row_that_could_not_be_counted_puts_its_customer_in_doubt() -> None:
    r = only(every("Birch, Inc.", 30, stop=150), unclear=("birch", "Nobody Known"))
    assert r.check == ("a row of theirs couldn't be counted or is there twice, so the amount may be wrong",)


@pytest.mark.parametrize("other", ["Birch Dental Holdings", "Birch Dentl", "Birch"])
def test_a_new_customer_with_nearly_the_same_name_may_be_the_same_one(other: str) -> None:
    r = only(every("Birch Dental", 30, stop=150), every(other, 30, start=140))
    assert r.check == (f"“{other}” may be the same customer, and began to order on {END - timedelta(days=140)}",)


@pytest.mark.parametrize("other, start", [("Birch Dental Holdings", 1000), ("Birch Rental Works", 140), ("Alder", 140)])
def test_another_customer_is_no_reason_to_doubt(other: str, start: int) -> None:
    assert only(every("Birch Dental", 30, stop=150), every(other, 30, start=start)).check == ()


def test_the_list_is_in_order_of_money_with_each_currency_apart_and_doubts_last() -> None:
    got = run(every("Small", 30, stop=150, cents=100), every("Large", 30, stop=150, cents=5_000),
              every("Euro", 30, stop=150, cents=90_000, currency="EUR"),
              [bill("Doubt", d, 10**8) for d in (500, 400, 300)])  # fmt: skip
    assert [r.customer for r in got.rows] == ["Large", "Small", "Euro", "Doubt"]
    assert got.value(STOPPED) == {"EUR": 13 * 90_000, "": 13 * 5_100}


@pytest.mark.parametrize("cents, currency, want", [
    (120_050, "", "$1,201"), (-120_049, "", "-$1,200"), (500, "EUR", "5 EUR"), (0, "", "$0")])  # fmt: skip
def test_money(cents: int, currency: str, want: str) -> None:
    assert slipping.money(cents, currency) == want


def test_a_month_in_which_nobody_was_billed() -> None:
    daily = [bill("Birch", d) for d in range(200) if not 50 <= d < 80]
    assert slipping.missing_stretch(Book(daily)) == (END - timedelta(days=80), END - timedelta(days=49))
    assert slipping.missing_stretch(Book([bill("Birch", d) for d in range(200)])) is None
    assert slipping.missing_stretch(Book(every("Birch", 30))) is None  # they bill once a month
    assert slipping.missing_stretch(Book(daily[:5])) is None
