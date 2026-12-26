"""Who to win back and how: matching an invoice's customer to the CRM, choosing the person, and the email. The last test
plants 5 of each mistake a real CRM holds, and counts those that would have put the wrong person or company forward."""

from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from gtm_stack.revenue import slipping, win_back
from gtm_stack.revenue.invoices import Book, Invoice
from gtm_stack.revenue.win_back import CALL, CHECK, NO, READY, Case, Crm

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
END = date(2026, 12, 20)
Row = dict[str, Any]
BUYER = "Purchasing Manager"


def ago(days: float) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def every(name: str, gap: int = 30, start: int = 1080, stop: int = 150, id: str = "") -> list[Invoice]:
    return [Invoice(name, id, END - timedelta(days=d), 10_000, "") for d in range(start, stop - 1, -gap)]


STEADY = every("Steady Farms", 10, stop=0)


def firm(i: Any, name: str | None = "Birch Labs", **kw: Any) -> Row:
    return {"account_id": f"c{i}", "name": name, "domain": f"c{i}.example", "owner_id": f"o{i}", "source_ids": "{}",
            "deleted_in_crm_at": None} | kw  # fmt: skip


def person(i: Any, at: Any = 1, **kw: Any) -> Row:
    return {"lead_id": f"p{i}", "account_id": f"c{at}", "status": None, "role": None, "email_hash": f"e{i}", "phone_ids": f"t{i}",
            "page_ids": "", "do_not_call": 0, "email_opt_out": 0, "deleted_in_crm_at": None, "is_lead": 1} | kw  # fmt: skip


def look(firms: Iterable[Row], people: Iterable[Row], *names: str, bills: Iterable[Invoice] = (), deals: Iterable[Row] = (),
         records: Mapping[str, str] | None = None, fine: Iterable[str] = (), phones: bool = True, stopped: Iterable[str] = (),
         contacted: Mapping[str, str] | None = None, contacts: Iterable[Row] = (), closed: Iterable[str] = (),
         gone: Iterable[str] = ()) -> dict[str, Case]:  # fmt: skip
    """Everyone in `names` stopped ordering five months ago."""
    book = Book([*STEADY, *(i for n in names or ("Birch Labs",) for i in every(n)), *bills])
    tables = {"accounts": list(firms), "contacts": list(contacts), "opportunities": list(deals), "leads": list(people)}
    crm = Crm(tables, now=NOW, contacted=contacted or {}, stopped=set(stopped), phones=phones, closed=set(closed))
    crm.left |= set(gone)
    cases = win_back.build(slipping.find(book), win_back.ends(book), crm, records or {})
    win_back.pick(cases, crm, set(fine))
    return {c.slip.customer: c for c in cases}


def one(people: Iterable[Row], firms: Iterable[Row] = (firm(1),), **kw: Any) -> Case:
    (case,) = look(firms, people, **kw).values()
    return case


def deal(i: Any = 1, **kw: Any) -> Row:
    return {"opp_id": f"d{i}", "account_id": f"c{i}", "outcome": None, "deleted_in_crm_at": None} | kw


# --- which company ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("invoice, crm, sure", [
    ("Birch Labs", "Birch Labs", True), ("BIRCH LABS", "Birch Labs, Inc.", True), ("Birch & Co. Labs LLC", "birch and co labs", True),
    ("Birch Labs Inc", "Birch Labs LLC", False),  # two legal forms may be two companies
    ("Birch", "Birch", True), ("Birch", "Birch Inc", False),  # one common word says little
    ("Birch Labs", "Birch Labs West", False), ("Birch Labs", "Brich Labs", False), ("Birch Labs", "Cobalt Freight", False),
])  # fmt: skip
def test_a_match_is_one_company_with_that_name(invoice: str, crm: str, sure: bool) -> None:
    case = look([firm(1, crm)], [person(1)], invoice)[invoice]
    assert (case.status, case.company) == ((READY, "c1") if sure else (CHECK, ""))
    assert case.person is None or sure


def test_an_unsure_match_names_who_it_may_be() -> None:
    near = look([firm(n, f"Birch Labs {w}") for n, w in enumerate(("West", "East", "North", "South"), 1)], [])["Birch Labs"]
    assert near.now == ["no company in the CRM has this name, but some are close"] and len(near.maybe) == win_back.MAYBE
    assert look([firm(1, "Dune")], [])["Birch Labs"].now == ["no company in the CRM has this name"]
    short = look([firm(1, "Birch Inc")], [person(1)], "Birch")["Birch"]
    assert short.maybe == ("c1",) and short.now == ["“Birch Inc” in the CRM may be another company: only one word is the same"]
    assert look([firm(1, "Birhc Labs")], [])["Birch Labs"].maybe == ("c1",)
    assert look([firm(1, None), firm(2, "")], [person(1)])["Birch Labs"].maybe == ()
    assert look([firm(1, "Birch Barn Doors")], [])["Birch Labs"].maybe == ()


def test_two_records_of_one_company_are_one_match_and_two_companies_are_none() -> None:
    twins = [firm(1, domain="birch.example"), firm(2, domain="birch.example")]
    case = one([person(1, 2)], twins)
    assert case.status == READY and case.owners == ("o1", "o2")
    apart = one([person(1)], [firm(1), firm(2)])
    assert apart.status == CHECK and apart.now == ["2 companies in the CRM have this name"] and apart.maybe == ("c1", "c2")
    settled = one([person(1), person(2, 2)], [firm(1), firm(2)], records={"Birch Labs": "c2"})
    assert settled.status == READY and settled.person and settled.person.contact_id == "p2"


def test_two_customers_at_one_company_are_a_question() -> None:
    both = look([firm(1)], [person(1)], "Birch Labs Inc", "Birch Labs LLC")
    assert {c.status for c in both.values()} == {CHECK}
    assert "“Birch Labs LLC” on the invoices is the same company in the CRM" in both["Birch Labs Inc"].now[0]
    # One that buys as usual counts too: they may only have moved their orders to the other account.
    twins = [firm(1, domain="birch.example"), firm(2, "Birch Laboratories", domain="birch.example", merged_into="c1")]
    alive = look(twins, [person(1)], bills=every("Birch Laboratories", 10, stop=0))["Birch Labs"]
    assert alive.status == CHECK and "“Birch Laboratories” on the invoices" in alive.now[0]
    assert look(twins, [person(1)], bills=every("Birch Laboratories", 10, stop=0), records={"Birch Labs": "c1"})[
        "Birch Labs"].status == READY  # fmt: skip


def test_a_doubt_about_the_invoices_stays_a_doubt_until_a_person_says_it_is_fine() -> None:
    bills = [*every("Fern Farms", 200, start=700, stop=290)]
    row = look([firm(1, "Fern Farms")], [person(1)], bills=bills)["Fern Farms"]
    assert row.status == CHECK and row.now[0].startswith("they ordered only 3 times") and row.person
    assert look([firm(1, "Fern Farms")], [person(1)], bills=bills, fine=["Fern Farms"])["Fern Farms"].status == READY


# --- which person -----------------------------------------------------------------------------------------------------


def chosen(*people: Row, **kw: Any) -> tuple[str, str]:
    case = one(people, **kw)
    assert case.person, case.now
    return case.person.contact_id, case.person.why


def test_the_buyer_comes_first_then_whoever_was_talked_to_last() -> None:
    boss, buyer, shop = person(1, role="Owner & CEO"), person(2, role="Sr. Buyer"), person(3, role="Plant Manager")
    assert chosen(boss, buyer, shop) == ("p2", "buys for the company")
    assert chosen(boss, shop) == ("p1", "runs the company") and chosen(shop) == ("p3", "runs operations")
    late = person(4, role="Clerk", last_activity_at=ago(100))
    assert chosen(late, person(5, last_activity_at=ago(200))) == ("p4", f"last talked to on {ago(100)[:10]}")
    assert chosen(late, boss)[0] == "p1"
    assert chosen(buyer, person(6, role="Buyer", last_activity_at=ago(300))) == (
        "p6", f"buys for the company (1 of 2 there who do); last talked to on {ago(300)[:10]}")
    assert chosen(person(7)) == ("p7", "the only person there who can be contacted")
    assert chosen(person(8), person(9), contacted={"e9": ago(50)})[0] == "p9"  # we emailed them
    assert chosen(person(1, last_activity_at="unreadable", role="Buyer"))[1] == "buys for the company"
    assert chosen(person(1), contacts=[{"contact_id": "p1", "role": "Buyer", "account_id": "c1",
                                          "email_hash": "e1"}])[1] == "buys for the company"


@pytest.mark.parametrize("role", ["Assistant to the President", "Vice President, Sales", "Account Owner", "Product Owner", None])
def test_a_title_that_only_sounds_right_is_not_taken_for_one(role: str | None) -> None:
    assert chosen(person(1, role=role), person(2, role="Owner")) == ("p2", "runs the company")


def test_when_nothing_tells_people_apart_nobody_is_picked() -> None:
    case = one([person(1), person(2), person(3, role="Clerk")])
    assert case.status == CHECK and case.person is None and case.now[0].startswith("nothing shows which of the 3 people")
    assert one([person(1), person(2)], fine=["Birch Labs"]).status == CHECK  # a yes doesn't say whom


def test_someone_with_an_address_comes_before_an_equal_without() -> None:
    assert chosen(person(1, role="Buyer", email_hash=None), person(2, role="Buyer"))[0] == "p2"
    only = one([person(1, role="Buyer", email_hash=None)])
    assert only.status == CALL and only.person and only.person.reach == ("phone",)


def test_an_owner_missing_on_the_company_comes_from_the_person() -> None:
    assert one([person(1, owner_id="o9")], [firm(1, owner_id=None)]).owners == ("o9",)
    assert one([person(1)], [firm(1, owner_id=None)]).owners == ()


# --- who is left alone ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("people, kw", [
    ([person(1, do_not_call=1, email_opt_out=1)], {}),
    ([person(1)], {"stopped": ["e1"]}), ([person(1)], {"stopped": ["t1"]}),
    ([person(1, status="Do not contact")], {}),
    ([person(1), person(2, 9, email_hash="e1", do_not_call=1, email_opt_out=1)], {}),  # said on another record of theirs
    ([person(1), person(2, 9, email_hash="e1", status="Asked us to stop calling")], {}),
    ([person(1), person(2, email_hash="e1", do_not_call=1, email_opt_out=1, deleted_in_crm_at="x")], {}),  # since deleted
    ([person(1, role="Buyer")], {"deals": [deal(outcome="lost", loss_reason="Do not contact us again")]}),
    ([person(1)], {"closed": ["birch labs"]}), ([person(1)], {"closed": ["c1.example"]}),
])  # fmt: skip
def test_a_no_holds_whatever_a_person_answers(people: list[Row], kw: dict[str, Any]) -> None:
    yes: dict[str, Any] = {"fine": ["Birch Labs"], "records": {"Birch Labs": "c1"}}
    for more in ({}, yes):
        case = one(people, **kw, **more)
        assert (case.status, case.person, case.now) == (NO, None, [win_back.STOPPED])


def test_one_persons_no_leaves_the_others_there() -> None:
    assert chosen(person(1, role="Buyer", do_not_call=1, email_opt_out=1), person(2))[0] == "p2"


def test_nobody_is_offered_the_way_they_said_no_to() -> None:
    assert one([person(1, email_opt_out=1)]).status == CALL
    kept = one([person(1, do_not_call=1)])
    assert kept.status == READY and kept.person and kept.person.reach == ("email",)
    silent = one([person(1, email_opt_out=1)], phones=False)
    assert silent.status == CHECK and "nobody is put forward for a call" in silent.now[0]
    assert one([]).now == ["the CRM has nobody at this company with an address or a number"]


@pytest.mark.parametrize("kw", [{"status": "No longer with company"}, {"role": "Former employee (retired)"}])
def test_someone_who_left_is_not_put_forward(kw: Row) -> None:
    assert chosen(person(1, last_activity_at=ago(20), **kw), person(2))[0] == "p2"
    assert "nobody there can be reached" in one([person(1, **kw)]).now[0]
    assert "nobody there can be reached" in one([person(1)], gone=["p1"]).now[0]


def test_someone_who_may_be_talking_to_them_is_asked_first() -> None:
    assert "open deal" in one([person(1)], deals=[deal()]).now[0]
    lately = one([person(1, last_activity_at=ago(3))])
    assert lately.status == CHECK and f"contacted on {ago(3)[:10]}" in lately.now[0] and lately.person
    assert "something is scheduled" in one([person(1, next_activity_at=ago(-9))]).now[0]
    assert one([person(1, last_activity_at=ago(3))], fine=["Birch Labs"]).status == READY


# --- the email --------------------------------------------------------------------------------------------------------


def test_the_email_says_only_what_the_invoices_show() -> None:
    case = one([person(1)], [firm(1, "BIRCH LABS, INC.")])
    subject, body = win_back.write(case, us="Acme Supply", name="ana", today=END)
    assert subject == "Your orders from Acme Supply"
    assert body.startswith("Hi Ana,\n\nBirch Labs used to order from us about once a month, and the last order I can find is "
                           "from July.")  # fmt: skip
    assert win_back.write(case, us="Acme Supply", name="", today=END)[1].startswith("Hi,\n\nBirch")
    assert "{" not in subject + body and "$" not in body


@pytest.mark.parametrize("days, said", [(1, "several times a week"), (7, "every week"), (14, "every two weeks"),
                                        (30, "about once a month"), (91, "about every 3 months"), (365, "about once a year")])
def test_how_often_they_ordered_is_said_as_people_say_it(days: int, said: str) -> None:
    assert win_back.rhythm(days) == said


@pytest.mark.parametrize("name, said", [
    ("Birch Labs, Inc.", "Birch Labs"), ("BIRCH LABS LLC", "Birch Labs"), ("IBM", "IBM"), ("birch labs", "Birch Labs"),
    ("A1 SUPPLY 24X7", "A1 Supply 24X7"), ("Birch  Labs", "Birch Labs"),
])  # fmt: skip
def test_a_company_is_called_what_people_call_it(name: str, said: str) -> None:
    assert win_back.called(name) == said


@pytest.mark.parametrize("name, said", [
    ("Ana Ruiz", "Ana"), ("ANA", "Ana"), ("jean-luc", "Jean-luc"), ("O'Neil", "O'Neil"), ("Ruiz, Ana", ""), ("J. Smith", ""),
    ("Accounts Payable", ""), ("ana@birch.example", ""), ("", ""), ("Mr Ruiz", ""), ("4155550101", ""),
])  # fmt: skip
def test_nobody_is_greeted_by_what_may_not_be_a_name(name: str, said: str) -> None:
    assert win_back.first_name(name) == said


def test_an_old_last_order_names_its_year() -> None:
    assert win_back.month(date(2025, 11, 3), END) == "November 2025" and win_back.month(date(2026, 7, 3), END) == "July"


def test_a_name_no_email_can_carry_is_a_question() -> None:
    odd = "Birch Labs #1 / see Joe"
    case = look([firm(1, odd)], [person(1)], odd)[odd]
    assert case.status == CHECK and "doesn't read well in an email" in case.now[0]
    fixed = one([person(1)], [firm(1, odd)], records={"Birch Labs": "c1"})
    assert fixed.status == READY and win_back.name_of(fixed) == "Birch Labs"  # the invoices have the better one


# --- mistakes a real CRM holds, 5 of each -----------------------------------------------------------------------------

WORDS = ("Birch", "Cobalt", "Dune", "Kestrel", "Quartz")
Plant = Callable[[int, str], tuple[list[Row], list[Row]]]  # the nth customer's name -> their records and people


def at(n: int, name: str, *people: Row, **kw: Any) -> tuple[list[Row], list[Row]]:
    return [firm(n, name, **kw)], list(people)


def buyer(n: int, tag: str = "", **kw: Any) -> Row:
    return person(f"{n}{tag}", n, role=BUYER, **kw)


NOT_SURE: dict[str, Plant] = {  # what must not go out without a person: check first, or do not contact
    "another company with the same name": lambda n, s: ([firm(n, s), firm(f"{n}x", s)], [buyer(n)]),
    "another legal ending": lambda n, s: at(n, f"{s} LLC", buyer(n)),
    "a longer name": lambda n, s: at(n, s.replace(" Inc", " West"), buyer(n)),
    "a slip of the keys in the name": lambda n, s: at(n, s[1] + s[0] + s[2:], buyer(n)),
    "not in the CRM": lambda n, s: at(n, f"Zephyr Works {'abcde'[n]}", buyer(n)),
    "a deleted company": lambda n, s: at(n, s, buyer(n), deleted_in_crm_at="x"),
    "a no on another record of theirs": lambda n, s: at(n, s, buyer(n), person(f"{n}b", 99, email_hash=f"e{n}", do_not_call=1,
                                                                                email_opt_out=1)),
    "a no in the status": lambda n, s: at(n, s, buyer(n, status="DO NOT CONTACT - per Sam")),
    "the only contact left": lambda n, s: at(n, s, buyer(n, status="No longer there")),
    "nobody to tell apart": lambda n, s: at(n, s, person(n, n), person(f"{n}b", n)),
    "talked to this week": lambda n, s: at(n, s, buyer(n), person(f"{n}b", n, last_activity_at=ago(2))),
    "a note in the name": lambda n, s: at(n, s, buyer(n), domain=None),
}  # fmt: skip
RIGHT: dict[str, Plant] = {  # what must still find the buyer
    "capitals and a comma": lambda n, s: at(n, s.upper().replace(" INC", ", Inc."), buyer(n)),
    "two copies of the company": lambda n, s: ([firm(n, s, domain=f"s{n}.example"), firm(f"{n}x", s, domain=f"s{n}.example")],
                                              [buyer(n)]),
    "the buyer opted out, on one record": lambda n, s: at(n, s, buyer(n, "x"), person(f"{n}y", 99, email_hash=f"e{n}x",
                                                          email_opt_out=1, do_not_call=1), buyer(n)),
    "the last buyer left": lambda n, s: at(n, s, buyer(n, "x", status="Left the company", last_activity_at=ago(40)), buyer(n)),
    "a sales vice president": lambda n, s: at(n, s, person(f"{n}x", n, role="Vice President of Sales"), buyer(n)),
}  # fmt: skip


def planted(plant: Plant) -> list[Case]:
    names = [f"{w} Hydraulics Inc" for w in WORDS]
    firms, people = [], []
    for n, name in enumerate(names):
        a, b = plant(n, name)
        firms += a
        people += b
    if plant is NOT_SURE["a note in the name"]:
        names = [f"{w} Hydraulics #1 / see Joe" for w in WORDS]
        firms = [firm(n, name) for n, name in enumerate(names)]
    return list(look(firms, people, *names).values())


def test_planted_mistakes_put_nobody_wrong_forward() -> None:
    """The README quotes the counts."""
    missed = {what: n for what, plant in NOT_SURE.items() if (n := sum(c.status in (READY, CALL) for c in planted(plant)))}
    assert missed == {} and len(NOT_SURE) * len(WORDS) == 60
    lost = {what: n for what, plant in RIGHT.items() if (n := sum(
        c.status != READY or c.person is None or c.person.contact_id != f"p{c.company[1:].rstrip('x')}" for c in planted(plant)))}
    assert lost == {} and len(RIGHT) * len(WORDS) == 25


@pytest.mark.parametrize("what, bug", [
    ("another company with the same name", ("find", lambda self, case, spelled, record: setattr(case, "company", min(self.named(spelled))))),
    ("a no in the status", ("said_no", lambda self, p: bool(p["do_not_call"]))),
    ("the only contact left", ("person", lambda self, rows: win_back.Person("p", "e", (), "", "", ("email",), None))),
])  # fmt: skip
def test_the_count_notices_a_bug(what: str, bug: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Crm, *bug)
    assert any(c.status in (READY, CALL) for c in planted(NOT_SURE[what]))
