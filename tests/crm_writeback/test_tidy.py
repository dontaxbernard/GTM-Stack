"""What a messy or empty field should say, one kind of field at a time. Every right answer here was planted by hand."""

from __future__ import annotations

import re

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.crm_writeback import tidy
from gtm_stack.crm_writeback.tidy import Idea, Near

HOUSE = ["(212) 555-0101", "(212) 555-0102", "(212) 555-0103"]


def one(obj: str, field: str, value: str, among: tuple[str, ...] = (), near: Near = tidy.NOWHERE) -> tuple[str, bool] | None:
    """The new value for one record, and whether it is sure; None when it is left as it is."""
    values = {"me": value} | {f"o{n}": v for n, v in enumerate(among)}
    x = tidy.ideas(obj, field, values, [], {"me": near}).get("me")
    return None if x is None else (x.value, x.sure)


# (kind of record, field, messy value, what the others say, the right answer, whether that is sure)
PLANTED = [
    ("contacts", "jobtitle", "SALES MANAGER", (), "Sales Manager", True),
    ("contacts", "jobtitle", "Sr. Sales Mgr", (), "Senior Sales Manager", True),
    ("contacts", "jobtitle", "Dir. of Operations", (), "Director of Operations", True),
    ("contacts", "jobtitle", "V.P. of Sales", (), "VP of Sales", True),
    ("contacts", "jobtitle", "vp of it", (), "VP of IT", True),
    ("contacts", "jobtitle", "ceo", (), "CEO", True),
    ("contacts", "jobtitle", "  Office   Manager ", (), "Office Manager", True),
    ("contacts", "Title", "Vice President, Sales", ("VP of Sales", "VP of Sales"), "VP of Sales", True),
    ("contacts", "Title", "HEAD OF GROWTH AND MARKETING", (), "Head of Growth and Marketing", True),
    ("contacts", "Title", "the owner", (), "The Owner", True),
    ("contacts", "Title", "SOLUTIONS ENGINEER", ("Solutions Lead", "Solutions Manager"), "Solutions Engineer", True),
    ("contacts", "Title", "WIDGET WRANGLER", (), "Widget Wrangler", False),
    ("contacts", "Title", "ZQT MANAGER", (), "ZQT Manager", False),
    ("contacts", "phone", "212.555.0101", (*HOUSE,), "(212) 555-0101", True),
    ("contacts", "phone", "2125550101", (*HOUSE,), "(212) 555-0101", True),
    ("contacts", "MobilePhone", " 212-555-0101 extension 7", (*HOUSE,), "(212) 555-0101 x7", True),
    ("contacts", "phone", "1-212-555-0101", ("+12125550102", "+12125550103"), "+12125550101", True),
    ("contacts", "phone", "2125550101", ("+12125550102", "+12125550103"), "+12125550101", False),
    ("contacts", "phone", "212-555-0101", ("+12125550102", "+12125550103"), "+12125550101", True),
    ("contacts", "phone", "555-0101", (), "", True),
    ("contacts", "phone", "0000000000", (), "", True),
    ("accounts", "name", "ALDER RIDGE FOODS, LLC", (), "Alder Ridge Foods, LLC", False),
    ("accounts", "name", "bank of the west inc.", (), "Bank of the West Inc.", False),
    ("accounts", "name", "HVAC PARTS OF RENO", (), "HVAC Parts of Reno", False),
]  # fmt: skip


@pytest.mark.parametrize(("obj", "field", "messy", "others", "right", "sure"), PLANTED)
def test_a_messy_value_gets_the_right_one(obj: str, field: str, messy: str, others: tuple[str, ...], right: str,
                                          sure: bool) -> None:  # fmt: skip
    assert one(obj, field, messy, others) == (right, sure)


def test_all_the_planted_messes_are_caught() -> None:
    caught = sum(one(obj, f, messy, others) == (right, sure) for obj, f, messy, others, right, sure in PLANTED)
    assert (caught, len(PLANTED)) == (24, 24)


@pytest.mark.parametrize(("obj", "field", "value", "others"), [
    ("contacts", "jobtitle", "CMO", ("Chief Medical Officer",) * 3),  # it can be marketing
    ("contacts", "jobtitle", "Head of Happiness", ()),
    ("contacts", "jobtitle", "Do not call him", ()),
    ("contacts", "jobtitle", "Sales it is", ()),
    ("contacts", "jobtitle", "VP Sales", ("VP of Sales",)),  # one each: no usual way
    ("contacts", "phone", "DO NOT CALL", HOUSE),
    ("contacts", "phone", "(212) 555-0101", HOUSE),
    ("contacts", "phone", "+1 212-555-0101", HOUSE),  # its country code would be lost
    ("contacts", "phone", "+52 55 5555 0101", HOUSE),
    ("contacts", "phone", "+2125550101", HOUSE),
    ("contacts", "phone", "+44 (0)20 +5550101", HOUSE),
    ("contacts", "phone", "212-555-0101 or 212-555-0102", HOUSE),
    ("contacts", "phone", "21-2555-0101", HOUSE),  # not grouped as such a number is
    ("contacts", "phone", "112-555-0101", HOUSE),  # no such area
    ("contacts", "phone", "212-555-0101 x7", ("+12125550102", "+12125550103")),  # no room for the extension
    ("accounts", "name", "IBM", ()), ("accounts", "name", "Alder Labs", ()), ("accounts", "name", "ebay", ()),
    ("accounts", "city", "reno", ()),
])  # fmt: skip
def test_what_is_right_or_unclear_is_left_alone(obj: str, field: str, value: str, others: tuple[str, ...]) -> None:
    assert one(obj, field, value, others) is None


def test_no_digit_of_a_phone_number_ever_changes() -> None:
    ways = ("212.555.0101", "2125550101", "(212)555-0101", "1 212 555 0101", "+12125550101", "212-555-0101 #22", "212 5550101",
            "212555 0101")  # fmt: skip
    for style in tidy.STYLES:
        for value in ways:
            x = tidy.phone(value, style, frozenset())
            now = re.sub(r"\D", "", x.value).removeprefix("1") if x else ""
            assert now in ("", re.sub(r"\D", "", value).removeprefix("1")), (style, value, x)
            assert x is None or tidy.writable(x.value)


def test_a_number_abroad_is_only_respelled_when_it_says_it_is_american() -> None:
    mexico, usa = frozenset({"mexico"}), frozenset({"united states"})
    assert tidy.phone("212-555-0101", tidy.STYLES[0], mexico) is None
    assert tidy.phone("555-0101", tidy.STYLES[0], mexico) is None
    assert tidy.phone("1-212-555-0101", tidy.STYLES[-1], mexico) == Idea("+12125550101", "the same number, written like most of yours")
    assert tidy.phone("2125550101", tidy.STYLES[-1], usa) == Idea("+12125550101", "the same number, written like most of yours")


def test_a_company_name_is_written_as_its_own_records_write_it() -> None:
    near = Near(names=["eBay  Parts", "eBay Parts", "EBAY PARTS", "Another"])
    assert one("accounts", "name", "EBAY PARTS", near=near) == ("eBay Parts", True)
    split = Near(names=["eBay Parts", "Ebay Parts"])
    assert one("accounts", "name", "EBAY PARTS", near=split) == ("Ebay Parts", False)


def test_an_empty_field_is_filled_only_from_what_the_crm_says() -> None:
    people = [{"email": "ana@alder.example", "city": "Reno", "name": "Alder Labs"},
              {"email": "ANA@alder.example", "city": "Reno"},  # the same person twice is one
              {"email": "bo@alder.example", "city": "reno", "name": "ALDER LABS"}, {}]  # fmt: skip
    near = tidy.of_people({"country": "USA"}, people, {"birch.example"})
    assert near.fill["site"] == Idea("alder.example", "2 of its contacts have an address there")
    assert near.fill["name"] == Idea("Alder Labs", "2 of its contacts name it so")
    assert near.fill["city"] == Idea("Reno", "2 of its contacts are there", False)
    assert near.countries == {"united states"} and "state" not in near.fill
    assert not tidy.of_people({}, people[:2], set()).fill["site"].sure  # one person may work somewhere else
    assert "site" not in tidy.of_people({}, people, {"alder.example"}).fill  # it is another company's
    two = [{"email": "a@alder.example", "city": "Reno"}, {"email": "b@birch.example", "city": "Napa"}]
    assert tidy.of_people({}, two, set()).fill == {}
    filled = tidy.ideas("accounts", "domain", {}, ["1", "2"], {"1": near})
    assert filled == {"1": near.fill["site"]}


def test_a_contact_gets_its_companys_name_and_is_asked_about_where_it_is() -> None:
    near = tidy.of_company({"country": "Canada"}, {"name": " Alder  Labs", "city": "Reno", "state": " "}, "US")
    assert near.fill == {"name": Idea("Alder Labs", "the company this contact is linked to"),
                         "city": Idea("Reno", "their company is there", False)}  # fmt: skip
    assert near.countries == {"canada", "united states"}
    shouted = tidy.of_company({}, {"name": "ALDER RIDGE LABS"})
    assert shouted.fill["name"] == Idea("Alder Ridge Labs", "the company this contact is linked to", False)
    assert tidy.of_company({}, {"name": "IBM"}).fill["name"] == Idea("IBM", "the company this contact is linked to", False)
    assert tidy.of_company({}, {}).fill == {}


def test_what_write_back_would_refuse_is_never_proposed() -> None:
    assert not tidy.writable("=1+1") and not tidy.writable("x" * (wb.MAX_TEXT + 1))
    assert tidy.writable("") and tidy.writable("+12125550101")
    near = {"1": Near({"name": Idea("=cmd", "planted")})}
    assert tidy.ideas("accounts", "name", {}, ["1"], near) == {}


def test_what_a_field_holds_goes_by_its_name() -> None:
    assert [tidy.role("contacts", n) for n in ("MobilePhone", "jobtitle", "MailingCity", "cell_no", "excellence", "tier")] == [
        "phone", "title", "city", "phone", "", ""]  # fmt: skip
    assert tidy.role("accounts", "Website__c") == "site" and tidy.role("opportunities", "name") == ""
    rows = {"1": {"name": "ALDER", "phone": ""}, "2": {"name": "Alder", "phone": "x"}, "3": {"name": "Alder"}, "4": {}}
    assert tidy.unsettled("accounts", ["name", "phone", "tier"], rows) == ["1", "2", "4"]
    assert tidy.by_role("accounts", {"BillingCity": "Reno", "city": "Napa", "tier": "a", "name": None}) == {"city": "Reno"}
