"""Values that read fine and are probably wrong. Each rule is tried on near misses too: a real record it must leave be."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from gtm_stack.quality import plausible

NOW = datetime(2026, 12, 23, 9, tzinfo=UTC)
ACCOUNTS = [{"account_id": "a1", "domain": "birch.example"}, {"account_id": "a2", "domain": "www.cedar.example"},
            {"account_id": "a3", "domain": ""}]  # fmt: skip


@pytest.mark.parametrize("name, site", [
    ("Test", ""), ("TEST do not use", ""), ("Test Company 3", ""), ("test account", ""), ("My Test Company", ""),
    ("Dummy record", ""), ("asdf", ""), ("asdfgh", ""), ("xxx", ""), ("Foo Bar", ""), ("Birch Labs (test)", ""),
    ("[TEST] Birch", ""), ("Birch - please delete", ""), ("Birch DON'T USE", ""), ("Sample Customer", ""),
    ("Birch", "example.com"), ("Birch", "asdf.test"), ("Dummy Corp", ""), ("zz test", ""),
])  # fmt: skip
def test_a_test_record_is_seen(name: str, site: str) -> None:
    assert plausible.test_record(name, site)


@pytest.mark.parametrize("name, site", [
    ("Test Rite Labs", "testrite.example"), ("Demo Dental", ""), ("Sample Foods", ""), ("Pilot Test Group", ""),
    ("Contest Media", ""), ("Example Design", ""), ("Fake Bake Tanning", ""), ("Birch (Texas)", ""),
    ("XX Fitness", ""), ("Testa Motors", "testa.example"), ("", ""), (None, None), ("Birch", "protest.org"),
])  # fmt: skip
def test_a_real_name_that_only_holds_the_word_is_left_alone(name: str | None, site: str | None) -> None:
    assert not plausible.test_record(name, site)


@pytest.mark.parametrize("address, machine", [
    ("noreply@x.test", True), ("no-reply@x.test", True), ("No.Reply+a1@x.test", True), ("do_not_reply@x.test", True),
    ("donotreply-billing@x.test", True), ("mailer-daemon@x.test", True), ("postmaster@x.test", True),
    ("bounce@x.test", True), ("notifications@x.test", True),
    ("noreen@x.test", False), ("reply@x.test", False), ("info@x.test", False), ("sales@x.test", False),
    ("nora.plyer@x.test", False), ("ana+noreply@x.test", False),
])  # fmt: skip
def test_only_an_address_nobody_reads_is_a_machines(address: str, machine: bool) -> None:
    assert plausible.machine_address(address) is machine


@pytest.mark.parametrize("address, filler", [
    ("none@none.example", True), ("NA@na.example", True), ("no.email1@noemail.example", True), ("test@fake.example", True),
    ("none@birch.test", False), ("ana@none.example", False), ("nadia@nadia.example", False), ("test@birch.example", False),
])  # fmt: skip
def test_only_an_address_that_fills_the_box_is_a_placeholder(address: str, filler: bool) -> None:
    assert plausible.placeholder_address(address) is filler


def test_a_company_below_zero_people_is_named_and_an_empty_count_is_not() -> None:
    assert plausible.account({"name": "Birch", "employees": -5}) == ["the number of employees is below zero"]
    assert plausible.account({"name": "Test", "domain": None, "employees": None}) == ["looks like a test record"]
    assert not plausible.account({"name": "Birch", "domain": "birch.example", "employees": 0})
    assert plausible.account({"name": "https://birch.example", "employees": 3035550100}) == [
        "no company has that many employees", "the name is a web address"]
    assert not plausible.account({"name": "Birch.com", "employees": 2_100_000})  # the largest employer there is


def test_people_at_the_wrong_company_or_listed_twice_are_named() -> None:
    def person(key: str, account: str, digest: str | None = None) -> dict[str, Any]:
        return {"contact_id": key, "account_id": account, "email_hash": digest or key}

    rows = [person("own", "a1"), person("wrong", "a1"), person("unlisted", "a1"), person("webmail", "a1"),
            person("no_site", "a3"), person("nowhere", "gone"), person("again", "a1", "own"),
            {"contact_id": "no_hash", "account_id": "a1"}, {"contact_id": "no_hash2", "account_id": "a1"}]  # fmt: skip
    accounts = [*ACCOUNTS, {"account_id": "a4", "domain": "birchlabs.example"}]
    rows += [person("slip", "a4")]
    mail = {"own": "birch.example", "wrong": "cedar.example", "unlisted": "birch-group.example",
            "slip": "brichlabs.example", "no_site": "cedar.example"}  # fmt: skip
    assert plausible.contacts(rows, accounts, mail) == {
        "slip": ["the address's domain is a letter or two from the company's website: may be misspelled"],
        "wrong": ["the address is on another company's website domain (a2)"],
        "nowhere": [plausible.NOT_LINKED], "again": ["the same address as contact own"]}  # fmt: skip


def deal(**over: Any) -> dict[str, Any]:
    return {"opp_id": "d", "account_id": "a1", "amount": 500, "stage": "Won", "outcome": "won",
            "created_at": "2026-11-01T00:00:00Z", "closed_at": "2026-11-20T00:00:00Z"} | over  # fmt: skip


@pytest.mark.parametrize("over, said", [
    ({}, []),
    ({"amount": -1}, ["the amount is below zero"]),
    ({"amount": 0}, ["won, but it has no amount"]),
    ({"amount": None}, ["won, but it has no amount"]),
    ({"amount": None, "outcome": "lost"}, []),
    ({"amount": 0, "outcome": "open", "closed_at": None}, []),  # an amount nobody has filled in yet
    ({"closed_at": "2026-10-01T00:00:00Z"}, ["closed before it was created"]),
    ({"closed_at": "2026-11-01T00:00:00Z"}, []),  # won the day it was entered
    ({"created_at": "2027-05-01T00:00:00Z", "closed_at": None}, ["created on a day that hasn't come yet"]),
    ({"closed_at": "2027-05-01T00:00:00Z"}, ["closed on a day that hasn't come yet"]),
    ({"closed_at": "2026-12-24T00:00:00Z"}, []),  # tomorrow, somewhere east of here
    ({"created_at": None, "closed_at": None}, []),
    ({"account_id": "gone"}, [plausible.NOT_LINKED]),
    ({"closed_at": None, "created_at": "2026-11-01T00:00:00Z"}, []),  # no deal here has one, so it isn't this one's
    ({"created_at": "1926-11-01T00:00:00Z"}, ["dated before 1990"]),
    ({"outcome": None, "closed_at": None, "created_at": "2022-01-01T00:00:00Z"},
     ["still open more than 3 years after it was created"]),
    ({"outcome": None, "closed_at": None, "created_at": "2024-06-01T00:00:00Z"}, []),
])  # fmt: skip
def test_a_deal_that_can_not_be_true_is_named(over: dict[str, Any], said: list[str]) -> None:
    assert plausible.deals([deal(**over)], ACCOUNTS, NOW).get("d", []) == said


def test_a_deal_is_held_against_the_others() -> None:
    rows = [deal(opp_id=f"d{n}", amount=1000 + n) for n in range(19)]
    rows += [deal(opp_id="slip", amount=1_009_000), deal(opp_id="undated", amount=1, closed_at=None),
             deal(opp_id="large", amount=400_000), deal(opp_id="both", amount=2)]  # fmt: skip
    assert plausible.deals(rows, ACCOUNTS, NOW, {"both"}) == {
        "slip": ["the amount is over 500 times the middle deal's"], "undated": ["won, but it has no close date"],
        "both": ["its stage and its won column disagree"]}  # fmt: skip
    assert "slip" not in plausible.deals(rows[10:20], ACCOUNTS, NOW)  # too few deals to have a middle


def test_only_the_same_deal_twice_is_a_repeat() -> None:
    rows = [deal(opp_id="first"), deal(opp_id="twin"), deal(opp_id="renewal", created_at="2026-11-02T00:00:00Z"),
            deal(opp_id="other company", account_id="a2"), deal(opp_id="bigger", amount=900),
            deal(opp_id="undated", created_at=None), deal(opp_id="undated too", created_at=None)]  # fmt: skip
    assert plausible.deals(rows, ACCOUNTS, NOW) == {
        "twin": ["the same company, amount, stage and create date as deal first"]}  # fmt: skip
