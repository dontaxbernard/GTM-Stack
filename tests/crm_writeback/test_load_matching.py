"""Which rows of a file a CRM already has (`crm_writeback.load`). Every company and person here is made up."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import Response
from gtm_stack.crm_writeback import load, load_run
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.email_sending import email_hash, suppression
from tests.crm_writeback.load_desk import Office, csv_text, table

BOTH = pytest.mark.parametrize("crm", ["hubspot", "salesforce"])
ANA = {"Company": "Birch Labs", "Website": "birch.example", "First Name": "Ana", "Last Name": "Ruiz",
       "Email": "ana@birch.example"}  # fmt: skip
DEAL = {"Company": "Birch Labs", "Website": "birch.example", "Deal Name": "Birch renewal", "Deal Stage": "Proposal",
        "Amount": "1200", "Close Date": "2026-03-31"}  # fmt: skip


@pytest.fixture
def hub(tmp_path: Path) -> Office:
    return Office("hubspot", tmp_path)


@pytest.fixture
def force(tmp_path: Path) -> Office:
    return Office("salesforce", tmp_path)


def without(row: dict[str, str], *gone: str, **more: str) -> dict[str, str]:
    return {k: v for k, v in row.items() if k not in gone} | more


# --- companies -----------------------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize(("name", "site", "row", "answer", "why"), [
    ("Birch Labs", "birch.example", {}, "fill", ""),
    ("Birch Labs, Inc.", "https://www.birch.example/about", {}, "fill", ""),
    ("Birch Labs LLC", "birch.example", {"Company": "Birch Labs Inc"}, "check", "same website, but another name"),
    ("Birch Labs", "birch.example", {"Company": ""}, "fill", ""),
    ("Alder Foods", "birch.example", {}, "check", "same website, but another name"),
    ("Birch Labs", "cedar.example", {}, "check", "same name, but another website"),
    ("Birch Labs", "", {}, "check", "same name, but no website"),
    ("Birch Labs", "birch.example", {"Website": "", "Email": ""}, "check", "same name, but no website"),
    ("Birch Lab", "birch.test", {"Company": "Birch Labs"}, "check", "almost the same name"),
    ("Alder Foods", "alder.example", {}, "add", ""),
])  # fmt: skip
def test_a_company_is_the_same_only_when_name_and_website_say_so(
        crm: str, tmp_path: Path, name: str, site: str, row: dict[str, str], answer: str, why: str) -> None:  # fmt: skip
    o = Office(crm, tmp_path)
    o.firm(name, site)
    ((said, because),) = o.answers(csv_text(ANA | row), "company")
    assert (said, why in because) == (answer, True), because


@BOTH
def test_people_go_to_the_fullest_copy_of_a_company_the_crm_has_twice(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.firm("Birch Labs", "birch.example")
    full = o.firm("Birch Labs", "birch.example", trade="Steel")
    assert o.answers(csv_text(ANA | {"Industry": "Foods"}), "company") == [
        ("same", "your CRM has this company 2 times: clean those up first")]  # fmt: skip
    assert o.load(csv_text(ANA)).status == "applied"
    assert list(o.w.at["contacts"].values()) == [full]
    assert len(o.w.recs["accounts"]) == 2


def test_two_legal_forms_of_one_name_are_asked_about(hub: Office) -> None:
    hub.firm("Birch Labs LLC")
    hub.firm("Birch Labs Inc")
    assert hub.answers(csv_text(ANA), "company") == [("check", "same website and name, but the legal forms differ")]


def test_a_company_with_no_name_is_not_added_but_its_people_are(hub: Office) -> None:
    text = csv_text(ANA | {"Company": ""})
    assert hub.answers(text, "company") == [("skip", "no name")]
    p = hub.plan(text)
    (row,) = [r for r in hub.table(p, load_run.ROWS_CSV) if r["record"] == "contact"]
    assert (row["answer"], "none is linked" in row["not_loaded"]) == ("add", True)
    assert hub.go(p).status == "applied"
    assert hub.w.at["contacts"] == {next(iter(hub.w.recs["contacts"])): ""}


def test_a_company_row_with_nothing_to_go_by_is_left_out(hub: Office) -> None:
    text = "Company,Website,Industry\n,,Steel\nBirch Labs,birch.example,Steel\n"
    assert hub.answers(text, "company") == [("skip", "no name and no website"), ("add", "")]


def test_one_id_on_two_companies_adds_only_the_first(hub: Office) -> None:
    text = ("Record ID,Company name,Company Domain Name\n1,Birch Labs,birch.example\n1,Alder Foods,alder.example\n")
    said = hub.answers(text, "company")
    assert sorted(said) == [("add", ""), ("skip", "its record id is also on leads-row-2, another company")]


def test_a_company_of_one_kind_of_address_only_says_where_its_people_write_from(hub: Office) -> None:
    p = hub.plan(csv_text(without(ANA, "Website")))
    (row,) = [r for r in hub.table(p, load_run.ROWS_CSV) if r["record"] == "company"]
    assert row["not_loaded"] == "website: not in the file; its people write from birch.example"
    hub.go(p)
    assert hub.all("accounts") == [{"name": "Birch Labs"}]


# --- people --------------------------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize(("there", "row", "answer", "why"), [
    ({}, {}, "fill", ""),
    ({"first": "Anna"}, {}, "check", "same email address, but the names differ"),
    ({"email": ""}, {}, "check", ""),
    ({"email": "", "phone": "415-555-0101"}, {"Phone": "+1 (415) 555-0101", "Email": ""}, "check", "same name and phone"),
    ({"first": "Bo", "email": "bo@birch.example"}, {}, "add", ""),
])  # fmt: skip
def test_a_person_is_the_same_only_when_enough_agrees(crm: str, tmp_path: Path, there: dict[str, Any],
                                                      row: dict[str, str], answer: str, why: str) -> None:  # fmt: skip
    o = Office(crm, tmp_path)
    o.person(**{"email": "ANA@birch.example", "at": o.firm(), **there})
    ((said, because),) = o.answers(csv_text(ANA | row))
    assert (said, why in because) == (answer, True), because


@BOTH
def test_two_records_that_are_both_this_person_are_never_guessed_between(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    at = o.firm()
    o.person(email="ana@birch.example", at=at)
    o.person(email="ana@birch.example", at=at)
    twice = "your CRM has this one 2 times: clean those up first"
    p = o.plan(csv_text(ANA | {"Job Title": "CEO"}))
    assert (o.table(p, load_run.ROWS_CSV)[1]["answer"], p.changes) == ("same", 0)
    assert o.answers(csv_text(ANA | {"Do Not Contact": "yes"})) == [("check", twice)]  # neither has heard


def test_what_an_earlier_load_added_is_known_again(hub: Office) -> None:
    text = csv_text(DEAL | {"Amount": "", "Website": "", "First Name": "Bo", "Last Name": "Lee"})
    hub.load(text)
    p = hub.plan(text)
    assert {k: n for k, n in p.answers.items() if n} == {
        ("accounts", "fill"): 1, ("contacts", "fill"): 1, ("opportunities", "fill"): 1}  # fmt: skip
    hub.w.recs["contacts"][next(iter(hub.w.recs["contacts"]))]["email"] = "bo@birch.example"
    hub.w.recs["opportunities"][next(iter(hub.w.recs["opportunities"]))]["dealstage"] = "13"
    again = hub.plan(text)  # someone worked on them since: still the same records, and their work stays
    assert (again.answers["opportunities", "fill"], again.changes) == (1, 0)
    assert [r["field"] for r in hub.table(again, load_run.DIFFERENT_CSV)] == ["stage"]


def say(o: Office, *said: str) -> None:
    """Answer the open questions in their order: "new", "", or the record each one is the same as."""
    asked = load_run.questions(o.checks.parent)
    for q, one in zip(asked, said, strict=True):
        rid = next((i for i, *_ in q.near if one not in ("new", "") and i.split()[0] == one), "")
        load_run.answer(o.checks.parent, q.id, "same" if rid else one, rid)


@BOTH
def test_what_a_person_called_new_is_added_once_however_often_it_is_loaded(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.firm("Birch Labs LLC")
    text = csv_text(without(ANA, "Website") | {"Company": "Birch Labs Inc"})
    o.plan(text)
    say(o, "new")
    o.load(text)
    assert o.answers(text, "company") == [("fill", "")]
    assert [x["name"] for x in o.all("accounts")] == ["Birch Labs LLC", "Birch Labs Inc"]
    assert o.all("contacts")[0]["at"] == "Birch Labs Inc"


def test_two_rows_alike_that_were_called_two_people_stay_two(hub: Office) -> None:
    row = without(ANA, "Email") | {"Phone": "415-555-0101"}
    text = csv_text(row, row)
    hub.plan(text)
    say(hub, "new")
    hub.load(text)
    p = hub.plan(text)
    ids = [r["record_id"] for r in hub.table(p, load_run.ROWS_CSV) if r["record"] == "contact"]
    assert (sorted(ids), p.answers["contacts", "fill"]) == (sorted(hub.w.recs["contacts"]), 2)


def test_new_counts_only_for_the_records_that_were_shown(hub: Office) -> None:
    hub.firm("Birch Labs", "cedar.example")
    text = csv_text(without(ANA, "First Name", "Last Name", "Email"))
    hub.plan(text)
    say(hub, "new")
    assert hub.answers(text, "company") == [("add", "")]
    hub.firm("Birch Labs", "")  # a rep types it in
    assert hub.answers(text, "company")[0][0] == "check"
    say(hub, "new")
    assert hub.answers(text, "company") == [("add", "")]


def test_new_still_counts_when_the_row_it_was_held_against_is_loaded(hub: Office) -> None:
    twin = ANA | {"First Name": "Bo", "Email": "bo@birch.example", "Phone": "415-555-0101"}
    text = csv_text(twin, twin | {"Email": "b.ruiz@birch.example"})
    hub.plan(text)
    say(hub, "new")
    hub.w.trouble = lambda what, rows: Response(400, {}, b"{}") if "b.ruiz" in str(rows) else None
    hub.load(text)
    assert hub.answers(text) == [("fill", ""), ("add", "")]


def test_a_row_said_to_be_one_that_is_open_again_waits_with_it(hub: Office) -> None:
    row = without(ANA, "Company", "Website") | {"Phone": "415-555-0101"}
    text = csv_text(row, row | {"Email": "a.ruiz@birch.example", "Do Not Contact": "yes"})
    hub.plan(text)
    say(hub, "+leads-row-2")
    assert hub.answers(text) == [("add", ""), ("same", "the same as leads-row-2")]
    hub.person("Ana", "Ruiz", phone="415-555-0101")  # a rep types someone like them in
    open_again = "same name and phone number; the email addresses differ or one is missing"
    assert hub.answers(text) == [("check", open_again), ("check", "the same as leads-row-2, which is not settled")]


@BOTH
def test_a_won_deal_the_crm_has_is_not_a_second_sale(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    text = csv_text(DEAL | {"Deal Stage": "Closed Won"})
    o.load(text)
    conn = sqlite3.connect(tmp_path / "warehouse.db")  # as if a person had typed it in
    with conn:
        conn.execute("DELETE FROM crm_adds")
    conn.close()
    assert o.answers(text, "deal") == [("fill", "")]


@BOTH
def test_two_companies_of_one_name_are_never_taken_for_copies(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    mine = o.firm("Birch Labs", "birch.example")
    o.firm("Birch Labs LLC", "birch-tx.example", trade="Steel")  # the fuller one, elsewhere
    o.load(csv_text(ANA))
    assert list(o.w.at["contacts"].values()) == [mine]


def test_a_company_row_that_fits_two_companies_says_so(hub: Office) -> None:
    text = csv_text(ANA, ANA | {"Website": "birch-tx.example", "Email": "ana@birch-tx.example"},
                    {"Company": "Birch Labs"})  # fmt: skip
    rows = hub.table(hub.plan(text), load_run.ROWS_CSV)
    assert [(r["answer"], r["why"]) for r in rows if (r["row"], r["record"]) == ("leads-row-4", "company")] == [
        ("skip", "more than one company in the files fits: give its website")]  # fmt: skip
    assert not [r for r in rows if (r["row"], r["record"]) == ("leads-row-4", "contact")]


# --- rows of the file that are one record ---


@BOTH
def test_half_a_name_is_never_added_to_another_one(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    oak = {"Last Name": "Oak", "Email": "shared@gmail.com"}
    text = csv_text(oak, {"First Name": "Anna", "Last Name": "Ruiz", "Email": "shared@gmail.com", "Job Title": "CEO"})
    o.plan(text)
    say(o, "+leads-row-2")
    p = o.plan(text)
    assert "'Anna' is not loaded, because leads-row-2 has another name" in o.table(p, load_run.ROWS_CSV)[1]["not_loaded"]
    o.go(p)
    ((one),) = o.all("contacts")
    assert (one.get("first"), one["last"], one["title"]) == (None, "Oak", "CEO")
    q = o.plan(text)  # and not on the next load, when it is a record of the CRM
    assert (q.answers["contacts", "fill"], q.changes) == (2, 0)
    assert [r["field"] for r in o.table(q, load_run.DIFFERENT_CSV)] == ["first name", "last name"]


def test_a_ticked_name_is_replaced_whole_or_not_at_all(hub: Office) -> None:
    hub.person("", "Oak", "ana@birch.example", hub.firm())
    text = csv_text(ANA)
    hub.plan(text)
    say(hub, next(iter(hub.w.recs["contacts"])))
    assert hub.plan(text, replace=("contacts.first name",)).changes == 0
    p = hub.plan(text, replace=("contacts.first name", "contacts.last name"))
    assert [r["value_after"] for r in hub.table(p, load_run.AFTER_CSV)] == ["Ana", "Ruiz"]


def test_two_rows_of_one_record_do_not_take_turns(hub: Office) -> None:
    rid = hub.firm(trade="Steel")
    text = csv_text(ANA | {"Industry": "Steel"}, {"Company": "Alder", "Website": "birch.example", "Industry": "Foods"})
    hub.plan(text)
    say(hub, rid)
    p = hub.plan(text, replace=("accounts.industry",))
    assert (p.answers["accounts", "fill"], p.changes) == (2, 0)
    assert "another row says something else, and came first" in [
        r["why_not_loaded"] for r in hub.table(p, load_run.DIFFERENT_CSV)]  # fmt: skip


def test_a_loaded_row_stays_its_own_record_when_a_copy_turns_up(force: Office) -> None:
    force.load(csv_text(ANA))
    (mine,) = force.w.recs["contacts"]
    force.person(email="ana@birch.example", at=force.w.at["contacts"][mine])
    p = force.plan(csv_text(ANA))
    assert [(r["answer"], r["record_id"]) for r in force.table(p, load_run.ROWS_CSV) if r["record"] == "contact"] == [
        ("fill", mine)]  # fmt: skip


@BOTH
def test_rows_that_are_a_known_record_only_together_are_asked_about(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.firm("Cedar Co", "cedar.example")
    o.person("Ana", "Ruiz", "", "", phone="415-555-0101")
    mail, phone = ({"First Name": "Ana", "Last Name": "Ruiz"} | x for x in (
        {"Email": "ana@birch.example"}, {"Email": "ana@birch.example", "Phone": "415-555-0101"}))  # fmt: skip
    text = csv_text(mail, phone)
    assert o.answers(text) == [("check", "its rows together look like this one"),
                    ("check", "the same as leads-row-2, which is not settled")]  # fmt: skip
    say(o, "new")
    assert o.answers(text) == [("add", ""), ("same", "the same as leads-row-2")]


def test_someone_nobody_could_find_again_is_not_loaded(hub: Office) -> None:
    assert hub.answers(csv_text(without(ANA, "Last Name", "Email"))) == [
        ("skip", "nothing to find them by later: give an email address, or a full name and a company or phone number")]


def test_a_person_with_no_name_or_no_way_to_tell_is_left_out(hub: Office, tmp_path: Path) -> None:
    nobody = without(ANA, "First Name", "Last Name") | {"Email": "not an address"}
    text = csv_text(ANA, nobody)
    p = hub.plan(text)
    rows = [r for r in hub.table(p, load_run.ROWS_CSV) if r["row"] == "leads-row-3" and r["record"] == "contact"]
    assert [(r["answer"], r["why"], r["not_loaded"]) for r in rows] == [
        ("skip", "no name and no address", "email: not an address that can be read for sure")]  # fmt: skip


def test_salesforce_needs_a_last_name_and_a_one_word_name_is_one(force: Office) -> None:
    only_mail = without(ANA, "First Name", "Last Name")
    assert force.answers(csv_text(only_mail | {"Company": "Birch Labs"})) == [("skip", "no last name")]
    force.load(csv_text(only_mail | {"Contact Name": "Cher"}))
    assert [x["last"] for x in force.all("contacts")] == ["Cher"]


@pytest.mark.parametrize(("lead", "row", "why"), [
    ({"Email": "ana@birch.example"}, {}, "already in Salesforce as a lead"),
    ({"Company": "Birch Labs"}, {}, "already in Salesforce as a lead"),
])
def test_a_salesforce_lead_is_asked_about_and_never_changed(force: Office, lead: dict[str, str], row: dict[str, str],
                                                            why: str) -> None:  # fmt: skip
    rid = force.w.put("leads", {"Name": "Ana Ruiz", **lead})
    row = row | {"Job Title": "CEO"}
    assert force.answers(csv_text(ANA | row)) == [("check", why)]
    said(force, "same")
    before = dict(force.w.recs["leads"][rid])
    assert force.answers(csv_text(ANA | {"Job Title": "CEO"})) == [("same", why)]
    force.load(csv_text(ANA | {"Job Title": "CEO"}))
    assert (force.w.recs["leads"][rid], force.w.recs["contacts"]) == (before, {})


def test_a_lead_who_asks_to_be_left_alone_is_shown_to_a_person(force: Office) -> None:
    force.w.put("leads", {"Name": "Ana Ruiz", "Email": "ana@birch.example"})
    text = csv_text(ANA | {"Email Opt Out": "yes"})
    assert force.plan(text).quiet == 1
    said(force, "same")
    p = force.plan(text)
    assert p.quiet == 1
    assert force.table(p, load_run.ROWS_CSV)[-1]["why"] == (
        "asks to be left alone, and is in Salesforce as a lead: mark it there")  # fmt: skip


def test_the_same_person_twice_in_the_files_is_one_record_with_both_rows_values(hub: Office) -> None:
    p = hub.plan(csv_text(ANA | {"Job Title": "CEO"}, ANA | {"Job Title": "Owner", "Phone": "415-555-0101"}))
    first, again = [r for r in hub.table(p, load_run.ROWS_CSV) if r["record"] == "contact"]
    assert (first["answer"], again["answer"], again["why"]) == ("add", "same", "the same as leads-row-2")
    assert again["not_loaded"] == "job title: 'Owner' is not loaded, because leads-row-2 says another"
    hub.go(p)
    (one,) = hub.all("contacts")
    assert (one["title"], one["phone"]) == ("CEO", "415-555-0101")


# --- the person's answers ------------------------------------------------------------------------------------------


def said(o: Office, answer: str, line: int = 0) -> None:
    """Type an answer in the list, as a person would in a spreadsheet."""
    rows = table(o.checks)
    rows[line]["decision"] = answer
    o.checks.write_text(csv_text(*rows), encoding="utf-8")


@BOTH
def test_same_and_new_do_what_they_say_and_are_kept(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    there = o.person("Anna", email="ana@birch.example", at=o.firm())
    text = csv_text(ANA | {"Job Title": "CEO"})
    assert o.answers(text)[0][0] == "check"
    said(o, " Same ")
    assert o.answers(text) == [("fill", "")]
    assert o.answers(text) == [("fill", "")]  # the answer is still in the list
    said(o, "new")
    if crm == "hubspot":
        assert o.answers(text) == [("skip", "HubSpot holds each email address once, and Anna Ruiz has this one")]
        return
    assert o.answers(text) == [("add", "")]
    o.load(text)
    assert {x["first"] for x in o.all("contacts")} == {"Ana", "Anna"}
    assert "title" not in {k for i, v in o.w.recs["contacts"].items() if i == there for k in v}


def test_an_answer_that_no_longer_fits_is_refused_or_dropped(hub: Office) -> None:
    there = hub.person("Anna", email="ana@birch.example", at=hub.firm())
    text = csv_text(ANA)
    hub.plan(text)
    said(hub, "perhaps")
    with pytest.raises(wb.WritebackError, match="the decision is same, new or nothing"):
        hub.plan(text)
    said(hub, "same")
    del hub.w.recs["contacts"][there]
    assert hub.answers(text) == [("add", "")]  # nothing looks like it any more
    hub.person("Anna", email="ana@birch.example", at=next(iter(hub.w.recs["accounts"])))  # merged: another id
    assert hub.answers(text)[0][0] == "check"
    said(hub, "new")
    hub.plan(csv_text(ANA | {"First Name": "Zoe", "Email": "zoe@birch.example"}))
    assert table(hub.checks) == []  # that row is not in the files any more


def test_two_answers_for_one_row_are_refused(hub: Office) -> None:
    at = hub.firm()
    hub.person("Anna", email="ana@birch.example", at=at)
    hub.person("Hanna", email="ana@birch.example", at=at)
    hub.plan(csv_text(ANA))
    said(hub, "same", 0)
    said(hub, "same", 1)
    with pytest.raises(wb.WritebackError, match="leads-row-2 has two different answers"):
        hub.plan(csv_text(ANA))


@pytest.mark.parametrize(("spoil", "why"), [
    (b"\xff\xfe\x00", "can't be read: save it as CSV UTF-8"), (b"row,name\n1,x\n", "lost some of its columns"),
])
def test_a_spoiled_list_of_answers_is_never_guessed_at(hub: Office, spoil: bytes, why: str) -> None:
    hub.plan(csv_text(ANA))
    hub.checks.write_bytes(spoil)
    with pytest.raises(wb.WritebackError, match=why):
        hub.plan(csv_text(ANA))


def test_people_wait_for_their_company_s_answer(hub: Office) -> None:
    hub.firm("Alder Foods", "birch.example")
    text = csv_text(ANA)
    assert hub.answers(text) == [("check", "its company needs an answer first (Birch Labs)")]
    said(hub, "same")
    assert hub.answers(text) == [("add", "")]


def test_a_person_at_a_company_that_several_fit_waits(hub: Office) -> None:
    rows = [{"Company": "Birch Labs", "Website": "birch.example"}, {"Company": "Birch Labs", "Website": "birch.test"}]
    person = {"First Name": "Ana", "Last Name": "Ruiz", "Company": "Birch Labs"}
    p = hub.plan(csv_text(*rows, person))
    assert ("check", "its company can't be told: several fit, or the file gives only an id") in [
        (r["answer"], r["why"]) for r in hub.table(p, load_run.ROWS_CSV)]  # fmt: skip


# --- "leave me alone" ----------------------------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize(("column", "yes", "mail", "calls"), [
    ("Email Opt Out", "yes", True, False), ("Do Not Call", "true", False, True), ("Do Not Contact", "x", True, True),
])  # fmt: skip
def test_a_no_is_carried_to_a_new_and_to_an_old_record(crm: str, tmp_path: Path, column: str, yes: str, mail: bool,
                                                       calls: bool) -> None:  # fmt: skip
    o = Office(crm, tmp_path)
    o.person("Bo", "Lee", "bo@birch.example", o.firm())
    bo = ANA | {"First Name": "Bo", "Last Name": "Lee", "Email": "bo@birch.example"}
    o.load(csv_text(ANA | {column: yes}, bo | {column: yes}))
    marks = ("do_not_contact", "do_not_call") if crm == "hubspot" else ("HasOptedOutOfEmail", "DoNotCall")
    for x in o.all("contacts"):
        assert [str(x.get(m)).lower() == "true" for m in marks] == [mail, calls], x
    assert len(o.w.recs["contacts"]) == 2


def test_a_no_on_another_row_with_the_same_address_counts(hub: Office) -> None:
    hub.load(csv_text(ANA, {"First Name": "Zed", "Last Name": "Oak", "Email": "ana@birch.example",
                            "Email Opt Out": "yes"}))  # fmt: skip
    assert [x.get("do_not_contact") for x in hub.all("contacts")] == ["true"]


def test_a_company_s_no_goes_to_its_people(hub: Office, tmp_path: Path) -> None:
    firm = {"Company": "Birch Labs", "Website": "birch.example", "Do Not Contact": "yes"}
    p = hub.plan(csv_text(firm, ANA))
    said_of = {r["record"]: (r["answer"], r["why"]) for r in hub.table(p, load_run.ROWS_CSV)}
    assert said_of["company"] == (
        "skip", "asks to be left alone, and your CRM has no field we can mark for that on a company")  # fmt: skip
    assert said_of["contact"][0] == "skip"
    hub.firm()
    p = hub.plan(csv_text(firm, ANA))
    assert "so its people here carry it" in hub.table(p, load_run.ROWS_CSV)[0]["not_loaded"]
    hub.go(p)
    assert [x["do_not_contact"] for x in hub.all("contacts")] == ["true"]


def test_a_no_on_a_deal_with_no_person_is_its_company_s(hub: Office) -> None:
    hub.firm()
    hub.load(csv_text(DEAL | {"Do Not Contact": "yes"}, ANA))
    assert [x["do_not_contact"] for x in hub.all("contacts")] == ["true"]


@BOTH
def test_who_told_us_to_stop_or_asked_to_be_erased_is_heard(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    bo, cy, di = (ANA | {"First Name": n, "Email": m} for n, m in (
        ("Bo", "Bo+list@birch.example"), ("Cy", "cy@birch.example"), ("Di", "di@birch.example")))  # fmt: skip
    conn = warehouse.connect(tmp_path / "warehouse.db")
    with conn:
        for mail, why, scope in (("bo@birch.example", "unsubscribe", "global"), ("cy@birch.example", "hard_bounce", "global"),
                                 ("cy@birch.example", "manual", "list:news")):  # fmt: skip
            suppression.put(conn, "acme", suppression.entry(reason=why, address=mail, scope=scope))
    lifecycle.erase_person(conn, "acme", email_hash("ana@birch.example"))
    conn.close()
    briefs.exclude(tmp_path, email_hash("di@birch.example"))
    text = csv_text(ANA, bo, cy, di)
    erased = ("skip", "asked to be erased: take them out of your file too")
    assert o.answers(text) == [erased, ("add", ""), ("add", ""), erased]
    o.load(text)
    no = "do_not_contact" if crm == "hubspot" else "HasOptedOutOfEmail"
    assert {x["first"]: str(x.get(no)).lower() == "true" for x in o.all("contacts")} == {"Bo": True, "Cy": False}


def test_with_no_field_for_it_someone_who_said_no_is_not_added(force: Office) -> None:
    force.w.hidden = {"HasOptedOutOfEmail", "DoNotCall"}
    text = csv_text(ANA | {"Do Not Call": "yes"}, ANA | {"Phone": "415-555-0101"})
    p = force.plan(text)
    why = "asks for no calls, and your CRM has no field we can mark for that"
    assert [(r["answer"], r["why"]) for r in force.table(p, load_run.ROWS_CSV) if r["record"] == "contact"] == [
        ("skip", why), ("skip", why)]  # fmt: skip
    force.person(email="ana@birch.example", at=force.firm())
    assert force.answers(csv_text(ANA | {"Do Not Contact": "yes"})) == [
        ("check", "asks for no calls and no email, and your CRM has no field we can mark for that")]  # fmt: skip


def test_a_no_the_crm_has_already_is_not_written_again(hub: Office) -> None:
    hub.person(email="ana@birch.example", at=hub.firm(), do_not_contact="true")
    assert hub.plan(csv_text(ANA | {"Do Not Contact": "yes"})).changes == 0


def test_a_no_on_a_row_that_needs_an_answer_counts_for_who_it_may_be(hub: Office) -> None:
    maybe = ANA | {"First Name": "Anna", "Unsubscribed": "yes"}
    hub.load(csv_text(ANA, maybe))
    assert [(x["first"], x["do_not_contact"]) for x in hub.all("contacts")] == [("Ana", "true")]


def test_a_field_with_two_choices_takes_its_own_word_for_yes(hub: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    real = type(hub.w).fields  # type: ignore[attr-defined]

    def fields(self: Any, kind: str) -> dict[str, Any]:
        out = {n: f for n, f in real(self, kind).items() if n != "do_not_call"}
        if "do_not_contact" in out:
            out["do_not_contact"] |= {"type": "enumeration", "options": [{"value": "No"}, {"value": "Yes"}]}
        return out

    monkeypatch.setattr(type(hub.w), "fields", fields)
    hub.load(csv_text(ANA | {"Do Not Contact": "x"}))
    assert [x["do_not_contact"] for x in hub.all("contacts")] == ["Yes"]


# --- deals ---------------------------------------------------------------------------------------------------------


@BOTH
def test_a_deal_goes_in_whole_and_once(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.load(csv_text(DEAL))
    (d,) = o.all("opportunities")
    assert (d["deal"], str(d["amount"]), d["day"][:10], d["at"]) == ("Birch renewal", "1200", "2026-03-31", "Birch Labs")
    assert d["stage"] == {"hubspot": "12", "salesforce": "Proposal"}[crm]
    assert o.answers(csv_text(DEAL), "deal") == [("fill", "")]
    assert o.plan(csv_text(DEAL)).changes == 0


@BOTH
@pytest.mark.parametrize(("row", "answer", "why"), [
    ({"Deal Name": "Birch upgrade"}, "add", ""),
    ({"Amount": "1500"}, "check", ""),
    ({"Company": "Alder Foods", "Website": "alder.example"}, "add", ""),
    ({"Deal Stage": "Handshake"}, "skip", "your CRM has no deal stage 'Handshake'"),
    ({"Deal Stage": ""}, "skip", "no stage"),
    ({"Deal Name": ""}, "skip", "no name"),
])  # fmt: skip
def test_what_a_deal_s_row_is(crm: str, tmp_path: Path, row: dict[str, str], answer: str, why: str) -> None:
    o = Office(crm, tmp_path)
    o.load(csv_text(DEAL))
    said_of = o.answers(csv_text(DEAL | row), "deal")
    assert [(a, why in w) for a, w in said_of] == [(answer, True)], said_of


def test_salesforce_needs_a_close_date(force: Office) -> None:
    assert force.answers(csv_text(without(DEAL, "Close Date")), "deal") == [("skip", "no close date")]


def test_a_deal_s_company_can_hold_it_back(hub: Office) -> None:
    hub.firm("Alder Foods", "birch.example")
    assert hub.answers(csv_text(DEAL), "deal") == [("check", "its company needs an answer first (Birch Labs)")]


@pytest.mark.parametrize(("amount", "extra", "currency", "answer"), [
    ("€1,200", {}, "", "skip"), ("€1,200", {}, "eur", "add"), ("1200 GBP", {}, "EUR", "skip"),
    ("1200", {"Currency": "usd"}, "USD", "add"), ("$1,200", {}, "", "add"),
])  # fmt: skip
def test_an_amount_in_another_currency_is_never_loaded_as_ours(
        force: Office, amount: str, extra: dict[str, str], currency: str, answer: str) -> None:  # fmt: skip
    ((got, why),) = force.answers(csv_text(DEAL | {"Amount": amount} | extra), "deal", currency=currency)
    assert (got, "your CRM has no field for that" in why) == (answer, answer == "skip")


def test_hubspot_takes_the_currency_it_has(hub: Office) -> None:
    hub.load(csv_text(DEAL | {"Amount": "€1,200"}))
    assert [(d["amount"], d["money"]) for d in hub.all("opportunities")] == [("1200", "EUR")]
    assert hub.answers(csv_text(DEAL | {"Deal Name": "Other", "Amount": "1200 NOK"}), "deal") == [
        ("skip", "its amount is in NOK, which is not a currency your CRM uses")]  # fmt: skip


def test_the_pipeline_a_row_names_wins(hub: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    real = type(hub.w).answer

    def answer(self: Any, method: str, path: str, query: dict[str, str], body: Any) -> Any:
        if path != "/crm/v3/pipelines/deals":
            return real(self, method, path, query, body)
        from tests.crm_writeback.load_world import reply

        return reply({"results": [{"id": p, "label": p, "stages": [
            {"id": f"{p}-1", "label": "Proposal", "metadata": {"isClosed": "false", "probability": "0.4"}}]}
            for p in ("New", "Renewals")] + [{"id": "empty", "label": "empty"}]})  # fmt: skip

    monkeypatch.setattr(type(hub.w), "answer", answer)
    monkeypatch.setattr(hub.w, "stages", [("Proposal", f"{p}-1", "false", "0.4") for p in ("New", "Renewals")])
    rows = [DEAL | {"Pipeline": "renewals"}, DEAL | {"Deal Name": "b", "Pipeline": ""},
            DEAL | {"Deal Name": "c", "Deal Stage": "Proposal (Renewals)"}]  # fmt: skip
    hub.load(csv_text(*rows))
    assert [d["pipeline"] for d in hub.all("opportunities")] == ["Renewals", "New", "Renewals"]


# --- values --------------------------------------------------------------------------------------------------------

TEXT, NUMBER = wb.Field("x", "text", True), wb.Field("x", "number", True)


@pytest.mark.parametrize(("name", "raw", "f", "got"), [
    ("website", "https://www.birch.example/x", TEXT, "birch.example"), ("website", "facebook.com/birch", TEXT, None),
    ("employees", "1,200", NUMBER, "1200"), ("employees", "11-50", NUMBER, None),
    ("phone", " (415)  555-0101 ext. 4", TEXT, "(415) 555-0101 ext. 4"), ("phone", "call me", TEXT, None),
    ("mobile", "12", TEXT, None), ("email", "ANA@Birch.example", TEXT, "ana@birch.example"),
    ("amount", "$1,200.50", NUMBER, "1200.5"), ("amount", "lots", NUMBER, None),
    ("industry", "real estate", wb.Field("x", "option", True, options=frozenset({"Real_Estate", "Foods"})), "Real_Estate"),
    ("industry", "Whales", wb.Field("x", "option", True, options=frozenset({"Foods"})), None),
])  # fmt: skip
def test_a_cell_is_loaded_as_the_crm_takes_it_or_not_at_all(name: str, raw: str, f: wb.Field, got: str | None) -> None:
    value, why = load.value(name, raw, f)
    assert (value, bool(why)) == (got, got is None)


@pytest.mark.parametrize(("name", "a", "b", "same"), [
    ("phone", "415-555-0101", "+1 (415) 555-0101", True), ("phone", "415-555-0101", "415-555-0102", False),
    ("website", "https://www.birch.example", "birch.example", True), ("close date", "2026-01-02T00:00:00Z", "2026-01-02", True),
    ("amount", "1200.0", "1200", True), ("industry", "Foods ", "foods", True), ("industry", "Foods", "Food", False),
])  # fmt: skip
def test_two_spellings_of_one_value_are_no_difference(name: str, a: str, b: str, same: bool) -> None:
    assert load.alike(name, a, b) is same


# --- records that are there ----------------------------------------------------------------------------------------


@BOTH
def test_only_what_is_empty_is_filled_unless_the_approver_ticks_more(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    at = o.firm(trade="Steel")
    o.person(email="ana@birch.example", at=at)
    row = ANA | {"Industry": "Foods", "Country": "Peru", "Job Title": "CEO", "Phone": "415-555-0101"}
    p = o.plan(csv_text(row, row | {"Job Title": "Owner"}, row))
    said_of = {(r["field"], r["file_says"]): r["why_not_loaded"] for r in o.table(p, load_run.DIFFERENT_CSV)}
    assert said_of == {("industry", "Foods"): "your CRM has a value",
                       ("phone", "415-555-0101"): "a contact detail: tick that these may be filled",
                       ("job title", "Owner"): "another row says something else, and came first"}  # fmt: skip
    assert (p.changes, p.differences) == (2, 3)
    o.go(p)
    assert (o.all("accounts")[0]["trade"], o.all("contacts")[0]["title"]) == ("Steel", "CEO")
    o.load(csv_text(row), replace=("accounts.industry",), details=True)
    assert (o.all("accounts")[0]["trade"], o.all("contacts")[0]["phone"]) == ("Foods", "415-555-0101")


def test_who_someone_is_can_never_be_replaced(hub: Office) -> None:
    assert not {"contacts.email", "contacts.phone", "contacts.mobile"} & set(load_run.columns())
    with pytest.raises(wb.WritebackError, match=r"contacts\.email is not a column that can be replaced"):
        hub.plan(csv_text(ANA), replace=("contacts.email",))


def test_a_field_we_may_not_write_is_said(hub: Office) -> None:
    hub.w.locked = {"industry"}
    p = hub.plan(csv_text(ANA | {"Industry": "Foods"}))
    assert hub.table(p, load_run.ROWS_CSV)[0]["not_loaded"] == "industry: your CRM doesn't let us write it"


def test_columns_nothing_is_loaded_from_are_named(hub: Office) -> None:
    assert hub.plan(csv_text(ANA | {"Shoe Size": "42", "Phone": "415-555-0101"})).unknown == ["leads.csv: Shoe Size"]


def test_a_person_at_no_company_is_loaded_on_their_own(hub: Office) -> None:
    hub.put("accounts", site="nameless.example")
    hub.load("First Name,Last Name,Email\nAna,Ruiz,ana@gmail.com\n")
    assert [(x["first"], "at" in x) for x in hub.all("contacts")] == [("Ana", False)]
    assert len(hub.w.recs["accounts"]) == 1


def test_a_no_in_other_words_means_leave_them_alone(hub: Office) -> None:
    hub.load(csv_text(ANA | {"GDPR status": "do not contact"}))
    assert [x.get("do_not_contact") for x in hub.all("contacts")] == ["true"]


def test_the_same_deal_in_two_currencies_is_asked_about(hub: Office) -> None:
    hub.load(csv_text(DEAL | {"Currency": "USD"}))
    ((answer, _),) = hub.answers(csv_text(DEAL | {"Currency": "EUR"}), "deal")
    assert answer == "check"


# --- what the review of the load broke ---


@BOTH
def test_an_answer_is_never_used_for_next_month_s_row(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    old = o.person("Ana", "Ruiz", phone="415-555-0101", at=o.firm())
    text = csv_text(ANA | {"Phone": "415-555-0101"})
    o.plan(text)
    said(o, "same")
    assert o.answers(text) == [("fill", "")]
    o.person("Ana", "Ruiz", phone="415-555-0102", at=o.firm("Alder Foods", "alder.example"))
    other = {"Company": "Alder Foods", "Website": "alder.example", "Email": "ana@alder.example"}
    assert o.answers(csv_text(ANA | other | {"Job Title": "CFO"}))[0][0] == "check"  # another Ana Ruiz, in the same row
    assert "CFO" not in o.w.recs["contacts"][old].values()


def test_an_answer_about_a_row_counts_only_while_that_row_says_the_same(hub: Office) -> None:
    row = without(ANA, "Company", "Website") | {"Phone": "415-555-0101"}
    second = row | {"Email": "a.ruiz@birch.example"}
    hub.plan(csv_text(row, second))
    say(hub, "+leads-row-2")
    assert [a for a, _ in hub.answers(csv_text(row, second))] == ["add", "same"]
    assert [a for a, _ in hub.answers(csv_text(row | {"Email": "ana@cedar.example"}, second))] == ["add", "check"]


def test_ids_survive_a_spreadsheet(hub: Office) -> None:
    hub.person("Anna", email="ana@birch.example", at=hub.firm())
    hub.plan(csv_text(ANA))
    (line,) = table(hub.checks)
    for cell in (line["crm_id"], line["code"]):  # a spreadsheet makes 201234567890 into 2.01235E+11
        with pytest.raises(ValueError, match="could not convert"):
            float(cell)


@BOTH
def test_a_company_with_two_legal_forms_is_not_guessed(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.firm("Birch Labs Inc", trade="Steel", staff="5")
    o.firm("Birch Labs")
    forms = "same website and name, but the legal forms differ"
    assert o.answers(csv_text(ANA | {"Company": "Birch Labs LLC"}), "company") == [("check", forms)]
    mine = o.firm("Birch Labs LLC")
    o.load(csv_text(ANA | {"Company": "Birch Labs LLC"}))
    assert list(o.w.at["contacts"].values()) == [mine]


@BOTH
def test_a_second_row_goes_where_the_first_was_said_to_be(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    there = o.person("Ana", "Ruiz", phone="415-555-0101", at=o.firm())
    mail = {"Email": "ana.ruiz@gmail.com"}
    text = csv_text(ANA | mail | {"Phone": "415-555-0101"}, without(ANA, "Company", "Website") | mail)
    o.plan(text)
    said(o, "same")
    assert o.answers(text) == [("fill", ""), ("fill", "")]
    ids = [r["record_id"] for r in o.table(o.plan(text), load_run.ROWS_CSV) if r["record"] == "contact"]
    assert ids == [there, there]


def test_a_deal_is_found_though_only_the_crm_names_its_currency(hub: Office) -> None:
    hub.put("opportunities", deal="Renewal", amount="7000", money="USD", day="2026-03-31T00:00:00Z", stage="12")
    row = without(DEAL, "Company", "Website") | {"Deal Name": "Renewal", "Amount": "7000", "Close Date": "2026-03-31"}
    assert hub.answers(csv_text(row), "deal")[0][0] == "check"


def test_a_deal_is_found_among_two_years_of_the_same_name(hub: Office) -> None:
    at = hub.firm()
    for n in range(24):
        hub.put("opportunities", at, deal="Monthly order", amount=str(100 + n), stage="12",
                day=f"{2024 + n // 12}-{n % 12 + 1:02}-15T00:00:00Z")  # fmt: skip
    row = DEAL | {"Deal Name": "Monthly order", "Amount": "123", "Close Date": "2025-12-15"}
    assert hub.answers(csv_text(row), "deal")[0][0] in ("fill", "check")


@BOTH
def test_a_won_deal_corrected_in_the_file_is_asked_about(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    won = DEAL | {"Deal Stage": "Closed Won", "Close Date": "2026-03-31"}
    o.load(csv_text(won))
    one = "same name at one company, and both closed in one week: may be one deal, corrected in the file"
    for change in ({"Amount": "9999"}, {"Close Date": "2026-04-02"}, {"Amount": ""}):
        assert o.answers(csv_text(won | change), "deal") == [("check", one)]
    assert o.answers(csv_text(won | {"Close Date": "2026-04-30"}), "deal") == [("add", "")]  # next month's order


def test_an_accent_typed_on_its_own_is_the_same_name(hub: Office) -> None:
    hub.firm("Café Olé", "")
    row = {"Company": "Cafe\u0301 Ole\u0301", "Website": "", "First Name": "", "Last Name": "", "Email": ""}
    assert hub.answers(csv_text(ANA | row), "company")[0][0] == "check"


@BOTH
def test_a_row_with_one_legal_form_goes_to_that_company_alone(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.firm("Birch Labs", staff="9", country="Peru")
    mine = o.firm("Birch Labs Inc")
    o.firm("Birch Labs LLC")
    o.load(csv_text(ANA | {"Company": "Birch Labs Inc", "Industry": "Steel"}))
    assert [x["name"] for x in o.all("accounts") if x.get("trade")] == ["Birch Labs Inc"]
    assert list(o.w.at["contacts"].values()) == [mine]


@BOTH
def test_a_second_row_goes_where_an_earlier_load_put_the_first(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    alone = without(ANA, "Company", "Website")
    o.load(csv_text(alone))
    ((rid, there),) = o.w.recs["contacts"].items()
    there["email" if crm == "hubspot" else "Email"] = "ana.new@birch.example"  # a rep corrected it
    p = o.plan(csv_text(alone, alone | {"Job Title": "CEO"}))
    assert [r["record_id"] for r in o.table(p, load_run.ROWS_CSV) if r["record"] == "contact"] == [rid, rid]


@BOTH
def test_a_deal_at_no_company_is_not_taken_for_one_at_a_company(crm: str, tmp_path: Path) -> None:
    o = Office(crm, tmp_path)
    o.load(csv_text(without(DEAL, "Company", "Website")))
    text = csv_text(DEAL)
    assert o.answers(text, "deal") == [("check", "same name, amount and close date, but one is at no company")]


def test_an_amount_never_gets_a_currency_it_was_not_in(hub: Office) -> None:
    at = hub.firm()
    rid = hub.put("opportunities", at, deal=DEAL["Deal Name"], amount="1200", day="2026-03-31T00:00:00Z", stage="12")
    text = csv_text(DEAL | {"Amount": "€1,200", "Close Date": "2026-03-31"})
    ((answer, why),) = hub.answers(text, "deal")
    assert (answer, why.endswith("doesn't say which currency it is in")) == ("check", True)
    said(hub, "same")
    p = hub.plan(text)
    assert "deal_currency_code" not in {r["field"] for r in hub.table(p, load_run.AFTER_CSV)}
    (kept,) = [r for r in hub.table(p, load_run.DIFFERENT_CSV) if r["field"] == "currency"]
    assert (kept["record_id"], kept["why_not_loaded"]) == (
        rid, "your CRM has an amount and doesn't say in which currency")  # fmt: skip
