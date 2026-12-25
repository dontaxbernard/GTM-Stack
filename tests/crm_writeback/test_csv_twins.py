"""People and deals listed twice in a CSV file: what becomes one row, what stays two, and why."""

from __future__ import annotations

from pathlib import Path

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_cleanup
from gtm_stack.crm_writeback import cleanup, csv_clean, csv_desk, csv_twins, worklist
from tests.crm_writeback import csv_people_stress
from tests.crm_writeback.test_csv_clean import COMPANIES, Shop, parse

HEAD = "Record ID,First Name,Last Name,Email,Associated Company IDs,Associated Company"
DEALS = "Record ID,Deal Name,Deal Stage,Amount,Close Date,Associated Company IDs"


def people(*rows: str, head: str = HEAD) -> str:
    return "\n".join((head, *rows)) + "\n"


def look(s: Shop) -> list[tuple[str, str]]:
    """The pairs that look alike and stay two rows: what they are and why."""
    s.lists()
    rows = parse((s.out / "cleanup" / "acme" / "csv" / csv_desk.ALIKE).read_bytes())
    return [(r[0], r[-1]) for r in rows[1:]]


def pairs(s: Shop) -> list[tuple[str, str, str]]:
    return [(p.record, p.record_id.removeprefix("csv:"), p.merge_record_id.removeprefix("csv:")) for p in s.lists()
            if p.kind == "merge" and p.record != "company"]  # fmt: skip


def one_row(tmp_path: Path, *rows: str, more: str = "", head: str = HEAD, **files: str) -> dict[str, str]:
    """The one row two become after a yes, by header."""
    s = Shop(tmp_path, people=people(*rows, head=head + more), **files)
    t = s.table(s.plan().run_id, "people")
    assert len(t) == 2, (t, look(s))
    return dict(zip(t[0], t[1], strict=True))


def two_rows(tmp_path: Path, *rows: str, more: str = "", head: str = HEAD, name: str = "people", **files: str) -> str:
    """Why two rows that look alike are not even asked about."""
    s = Shop(tmp_path, **{name: people(*rows, head=head + more)}, **files)
    assert not pairs(s)
    [(_, why)] = look(s)
    return why


def say_no(s: Shop, gone: str) -> None:
    with pytest.raises(wb.WritebackError, match="nothing to clean"):
        s.plan({gone: "no"})


CHAIN = """Record ID,Company name,Website
1,Acme,acme.example
2,Acme Inc,acme.example
3,Acme Incorporated,acme.example
"""


def test_a_row_others_go_into_waits_for_the_next_cleanup(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies=CHAIN, people=people(*(f"9{n},Ana,Ruiz,ana@acme.example,," for n in "123")))
    plan = s.plan({"2": "swap", "3": "yes", "people-row-3": "swap", "people-row-4": "yes"})
    assert [(p.keep, p.merge) for p in plan.pairs] == [("1", "3"), ("people-row-2", "people-row-4")]
    assert [(p.keep, p.merge, why) for p, why in plan.blocked] == [
        ("2", "1", csv_desk.NEXT_TIME), ("people-row-3", "people-row-2", csv_desk.NEXT_TIME)]  # fmt: skip
    s.finish(plan.run_id)
    clean = {name: (s.folder(plan.run_id) / csv_desk.CLEAN / f"{name}.csv").read_bytes() for name in ("companies", "people")}
    s.bring(**clean)
    again = s.plan({"2": "swap", "people-row-3": "swap"})
    assert (len(again.pairs), again.blocked) == (2, [])
    assert [r[0] for r in s.table(again.run_id)[1:]] == ["2"] and [r[0] for r in s.table(again.run_id, "people")[1:]] == ["92"]


def test_a_no_from_an_earlier_month_holds_when_a_third_row_links_the_two(tmp_path: Path) -> None:
    one, two, new = CHAIN.splitlines()[1:]
    head = CHAIN.splitlines()[0]
    s = Shop(tmp_path, companies="\n".join((head, two, new)) + "\n")
    say_no(s, "3")
    s.bring(companies="\n".join((head, one, two, new)) + "\n")
    with pytest.raises(wb.WritebackError, match="companies 2 and 3 got a no, now or in an earlier month"):
        s.plan()
    assert len(s.plan({"2": "yes", "3": "no"}).pairs) == 1


def test_rows_in_a_long_chain_go_from_the_far_end(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies="""Record ID,Company name,Website
1,Acme Inc,acme.example
2,"Acme, Inc.",acme.test
3,Acme Europe,acme.test
4,ACME Europe,acme.test
""")
    for left in (3, 2, 1):
        plan = s.plan()
        assert len(plan.pairs) == 1 and {why for _, why in plan.blocked} <= {csv_desk.NEXT_TIME}, plan
        assert len(s.table(plan.run_id)) == left + 1
        s.finish(plan.run_id)
        s.bring(companies=(s.folder(plan.run_id) / csv_desk.CLEAN / "companies.csv").read_bytes())
    assert [r[1] for r in s.table(plan.run_id, where=csv_desk.CLEAN)[1:]] == ["Acme Inc"]


# --- one row ---------------------------------------------------------------------------------------------------------


def test_the_second_row_fills_the_first_and_is_kept_whole(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies=COMPANIES, people=people(
        "91,Ana,Ruiz,ana@acme.example,1,Acme,CEO,,yes", "92,ANA,Ruiz,Ana@acme.example,1,Acme,Boss,212-555-0101,",
        head=HEAD + ",Job Title,Phone Number,Email Opt In"))  # fmt: skip
    assert pairs(s) == [("contact", "people-row-2", "people-row-3")]
    run = s.plan({"people-row-3": "yes"}).run_id
    assert s.table(run, "people")[1:] == [["91", "Ana", "Ruiz", "ana@acme.example", "1", "Acme", "CEO", "212-555-0101", "yes"]]
    assert s.table(run, "people", "taken-out")[1:] == [
        ["92", "ANA", "Ruiz", "Ana@acme.example", "1", "Acme", "Boss", "212-555-0101", ""]]  # fmt: skip
    changed = parse((s.folder(run) / cleanup.AFTER_CSV).read_bytes())
    assert ["people.csv", "3", "Job Title", "Boss", "CEO", "row taken out: merged into row 2 of people.csv"] in changed
    s.finish(run)
    assert ["merge", "contact", "people-row-2", "Ana Ruiz", "", "", "", "people-row-3", "", "merged", ""] in parse(
        (s.folder(run) / cleanup.RESULT_CSV).read_bytes())  # fmt: skip


@pytest.mark.parametrize("swap", [False, True])
def test_a_do_not_contact_on_either_row_is_kept(tmp_path: Path, swap: bool) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,,no,yes", "92,Ana,Ruiz,ana@acme.example,,,yes,no",
                                     head=HEAD + ",Do Not Contact,Email Opt In"))  # fmt: skip
    [(_, keep, gone)] = pairs(s)
    assert keep == "people-row-3"  # whoever said no is kept
    [_, row] = s.table(s.plan({gone: "swap" if swap else "yes"}).run_id, "people")
    assert row[-2:] == ["yes", "no"]


def test_an_empty_consent_cell_takes_no_yes_away(tmp_path: Path) -> None:
    row = one_row(tmp_path, "91,Ana,Ruiz,ana@acme.example,,,yes,x", "92,Ana,Ruiz,ana@acme.example,,,,",
                  more=",Email Opt In,Notes")  # fmt: skip
    assert row["Email Opt In"] == "yes"


def test_a_no_in_words_fills_an_empty_cell(tmp_path: Path) -> None:
    row = one_row(tmp_path, "91,Ana,Ruiz,ana@acme.example,1,Acme,", "92,Ana,Ruiz,ana@acme.example,,,Do not call",
                  more=",Notes", companies=COMPANIES)  # fmt: skip
    assert row["Notes"] == "Do not call" and row["Associated Company"] == "Acme"


def test_ids_that_named_the_second_row_name_the_first(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people(
        "91,Ana,Ruiz,ana@acme.example,,,,51", "92,Ana,Ruiz,ana@acme.example,,,,52;51", "93,Bo,Oh,bo@birch.example,,,92,52",
        head=HEAD + ",Reports To ID,Associated Deal IDs"), deals=people(
        "51,Order,Open,900,,,92;93,92", "52,Site,Open,100,,,91;92,", head=DEALS + ",Associated Contact IDs,Contact ID"))  # fmt: skip
    s.lists()
    run = s.plan("yes").run_id
    [_, ana, bo] = s.table(run, "people")
    assert ana[0] == "91" and ana[-1] == "51;52" and bo[-2] == "91"  # with both lists of deals
    assert [r[-2:] for r in s.table(run, "deals")[1:]] == [["91;93", "91"], ["91", ""]]
    assert ["deals.csv", "2", "Contact ID", "92", "91", "merged into Ana Ruiz"] in parse(
        (s.folder(run) / cleanup.AFTER_CSV).read_bytes())  # fmt: skip


def test_an_id_that_came_from_the_second_row_is_followed_too(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people(
        "91,Ana,Ruiz,ana@acme.example,,,,x,CEO", "92,Ana,Ruiz,ana@acme.example,,,93,,", "93,Bo,Oh,bo@birch.example,,,,,",
        "94,Bo,Oh,bo@birch.example,,,,y,COO", head=HEAD + ",Reports To ID,Notes,Job Title"))  # fmt: skip
    [_, ana, bo] = s.table(s.plan().run_id, "people")
    assert ana[0] == "91" and bo[0] == "94" and ana[6] == "94"


def test_a_name_is_never_made_of_two(tmp_path: Path) -> None:
    row = one_row(tmp_path, "91,Annie,,ana@acme.example,,,x,CEO", "92,Ana,Ruiz,ana@acme.example,,,,", more=",Notes,Job Title")
    assert (row["First Name"], row["Last Name"]) == ("Annie", "")  # the other row is kept whole in taken-out/


def test_an_address_never_gets_what_was_found_out_about_none(tmp_path: Path) -> None:
    why = two_rows(tmp_path, "91,Ana,Ruiz,,1,Acme,no,CEO,x", "92,Ana,Ruiz,ana@acme.example,1,Acme,no answer,,",
                   more=",Email Verified,Job Title,Notes", companies=COMPANIES)  # fmt: skip
    assert why == "each says something of its own under 'Email'"


def test_two_lost_deals_are_one_only_when_all_agrees(tmp_path: Path) -> None:
    rows = "51,Order,Closed Lost,900,2026-01-02,", "52,Order,Closed Lost,500,2026-02-02,"
    s = Shop(tmp_path / "a", companies=COMPANIES, deals=people(*(f"{r}1" for r in rows), head=DEALS))
    assert not pairs(s) and not look(s)
    s = Shop(tmp_path / "b", companies=COMPANIES, deals=people(f"{rows[0]}1", f"52{rows[0][2:]}1", head=DEALS))
    assert len(pairs(s)) == 1


def test_a_no_to_two_companies_holds_for_their_people(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies=COMPANIES, people=people("91,Ana,Ruiz,ana@acme.example,1,Acme",
                                                          "92,Ana,Ruiz,ana@acme.example,2,Acme Inc"))  # fmt: skip
    assert len(pairs(s)) == 1
    say_no(s, "2")
    assert not pairs(s) and look(s) == [("contact", "they are at different companies")]


def test_a_row_that_may_go_is_not_corrected(tmp_path: Path) -> None:
    ana = "Ana,Ruiz,ana@acme.example,,,"
    s = Shop(tmp_path, people=people(f"91,{ana}", f"92,{ana}", head=HEAD + ",Job Title"))

    def asked() -> set[str]:
        return {p.record_id for p in s.lists() if p.kind != "merge"}

    assert asked() == {"csv:people-row-2"}
    say_no(s, "people-row-3")
    assert asked() == {"csv:people-row-2", "csv:people-row-3"}


def test_an_id_the_first_row_lacks_moves_to_it(tmp_path: Path) -> None:
    row = one_row(tmp_path, ",Ana,Ruiz,ana@acme.example,,,CEO,x", "92,Ana,Ruiz,ana@acme.example,,,,", more=",Job Title,Notes")
    assert row["Record ID"] == "92"


def test_pointers_wait_for_the_last_row_with_an_id(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,,CEO,x", "92,Ana,Ruiz,ana@acme.example,,,,",
                                     "92,Ana,Ruiz,ana@acme.example,,,,", head=HEAD + ",Job Title,Notes"),
             deals=people("51,Order,Open,900,,,92", head=DEALS + ",Contact ID"))  # fmt: skip
    assert s.table(s.plan({"people-row-3": "yes"}).run_id, "deals")[1][-1] == "92"  # row 4 still has it
    assert s.table(s.plan("yes").run_id, "deals")[1][-1] == "91"


def test_companies_merged_in_the_same_plan_bring_their_people_together(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies=COMPANIES, people=people("91,Ana,Ruiz,ana@acme.example,1,Acme",
                                                          "92,Ana,Ruiz,ana@acme.example,2,Acme Inc"))  # fmt: skip
    p = s.plan({"2": "yes", "people-row-3": "yes"})
    assert [r[4:] for r in s.table(p.run_id, "people")[1:]] == [["1", "Acme"]] and not p.blocked
    p = s.plan({"2": "no", "people-row-3": "yes"})
    assert [why for _, why in p.blocked] == ["they are at different companies"] and len(s.table(p.run_id, "people")) == 3


def test_two_rows_about_one_deal(tmp_path: Path) -> None:
    s = Shop(tmp_path, companies=COMPANIES, deals=people(
        "51,Big order,Closed Won,900,2026-01-02,1,", "52,big order,Closed Won (Sales),$900,2026-01-02,1,A-1",
        "53,Site,Open,100,2026-05-01,3,", "54,Site,Closed Won,120,2026-05-02,3,", head=DEALS + ",Order No"))  # fmt: skip
    made = [p for p in s.lists() if p.record == "deal"]
    assert [(p.record_id, p.merge_record_id, p.suggestion) for p in made] == [
        ("csv:deals-row-3", "csv:deals-row-2", "check first"), ("csv:deals-row-5", "csv:deals-row-4", "check first")]
    assert made[1].details["keep_about"] == "id 54; at Birch; 120; won; closes 2026-05-02"
    p = s.plan({"deals-row-2": "yes", "deals-row-4": "yes"})
    assert [r[0] for r in s.table(p.run_id, "deals")[1:]] == ["52", "54"]
    with s.desk() as d:
        c = d.confirmation(p.run_id)
    assert c.phrase == "MERGE 2" and c.pairs == {"opportunities": 2}
    assert any(w.startswith("2 pair(s) of deals become one row each") for w in c.warning)
    assert not any("companies become one" in w for w in c.warning)
    assert c.merges[1] == (
        "merge deal 'Site' (deals-row-4: id 53; at Birch; 100; open; closes 2026-05-01) into 'Site' (deals-row-5: id 54; at "
        "Birch; 120; won; closes 2026-05-02). 4 value(s) are left out: Deal Stage 'Open' (stays 'Closed Won'); Amount '100' "
        "(stays '120'); Close Date '2026-05-01' (stays '2026-05-02'); Record ID '53' (stays '54'). CHECK FIRST: same name at "
        "one company, but the amount, the date or the stage differs: may be two deals.")  # fmt: skip
    assert "What two people or two deals disagree on is on their line." in " ".join(c.warning)


def test_a_won_deal_never_goes_into_one_that_is_not(tmp_path: Path) -> None:
    s = Shop(tmp_path, deals=people("53,Site,Open,100,,3", "54,Site,Closed Won,120,,3", head=DEALS))
    p = s.plan({"deals-row-2": "swap"})
    assert [why for _, why in p.blocked] == [
        "the one that would be left out is won, and the other is not: keep that one instead"]  # fmt: skip


# --- two rows, and why -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("more", "a", "b", "column"), [
    (",Notes", "likes tea", "likes coffee", "Notes"),
    (",LinkedIn", "linkedin.com/in/ana", "linkedin.com/in/ana2", "LinkedIn"),
    (",Order No", "A-1", "A-2", "Order No"),
    (",Phone Number", "212-555-0101", "212-555-0102", "Phone Number"),
    (",Phone Number", "212-555-0101 x1", "212-555-0101 x2", "Phone Number"),
    (",Phone Number", "212-555-0101", "ask Bo", "Phone Number"),
    (",Job Title", "CEO", "Do not call", "Job Title"),
    (",Owner Name Notes", "met Bo", "met Cy", "Owner Name Notes"),
    (",", "one", "two", "column 7"),
])  # fmt: skip
def test_what_only_one_row_says_keeps_both(tmp_path: Path, more: str, a: str, b: str, column: str) -> None:
    why = two_rows(tmp_path, f"91,Ana,Ruiz,ana@acme.example,,,{a}", f"92,Ana,Ruiz,ana@acme.example,,,{b}", more=more)
    assert why == f"each says something of its own under {column!r}"


@pytest.mark.parametrize(("a", "b"), [
    ("Ana,Ruiz,ana@acme.example,1,Acme", "Ana,Ruiz,ana.ruiz@acme.example,1,Acme"),
    ("Ana,Ruiz,ana@acme.example,1,Acme", "Ana,Ruiz,ana@acme.example (left),1,Acme"),
])  # fmt: skip
def test_two_addresses_need_two_rows(tmp_path: Path, a: str, b: str) -> None:
    assert two_rows(tmp_path, f"91,{a}", f"92,{b}", companies=COMPANIES).endswith("under 'Email'")


@pytest.mark.parametrize(("a", "b", "why"), [
    ("1,Acme", "3,Birch", "they are at different companies"),
    ("1,Acme", ",Oak;Elm", "each says something of its own under 'Associated Company'"),
    ("1,Acme", "1;3,Acme", "each says something of its own under 'Associated Company IDs'"),
    ("1,Acme", "1,Acme;Birch", "each says something of its own under 'Associated Company'"),
    (",Twin", ",Birch", "each says something of its own under 'Associated Company'"),
    (",", "1,Acme", ""), ("1,Acme", "1,ACME Inc", ""),
])  # fmt: skip
def test_the_company_of_two_rows(tmp_path: Path, a: str, b: str, why: str) -> None:
    rows = f"91,Ana,Ruiz,ana@acme.example,{a}", f"92,Ana,Ruiz,ana@acme.example,{b}"
    companies = COMPANIES + "8,Twin,twin.example,,,\n9,Twin,other.example,,,\n"  # a name that says neither
    if why:
        assert two_rows(tmp_path, *rows, companies=companies) == why
    else:
        assert one_row(tmp_path, *rows, companies=companies)["Associated Company IDs"] == "1"


@pytest.mark.parametrize(("site", "one"), [("https://www.acme.example/x", True), ("other.example", False)])
def test_a_site_of_their_own_keeps_both(tmp_path: Path, site: str, one: bool) -> None:
    rows = "91,Ana,Ruiz,ana@acme.example,1,Acme,acme.example", f"92,Ana,Ruiz,ana@acme.example,1,Acme,{site}"
    if one:
        assert one_row(tmp_path, *rows, more=",Company Website", companies=COMPANIES)["Company Website"]
    else:
        assert "Company Website" in two_rows(tmp_path, *rows, more=",Company Website", companies=COMPANIES)


def test_without_an_id_on_every_row_a_date_may_be_an_order(tmp_path: Path) -> None:
    rows = "Ana,Ruiz,ana@acme.example,2026-01-02", "Ana,Ruiz,ana@acme.example,2026-02-03"
    assert "Create Date" in two_rows(tmp_path / "a", *rows, head="First Name,Last Name,Email,Create Date")
    row = one_row(tmp_path / "b", f"91,{rows[0]}", f"92,{rows[1]}", head="Record ID,First Name,Last Name,Email,Create Date")
    assert row["Create Date"] == "2026-01-02"


def test_a_file_whose_ids_are_the_deals_ids_keeps_two_people(tmp_path: Path) -> None:
    head = "Deal ID,First Name,Last Name,Email,Deal Name,Deal Stage"
    assert "'Deal ID'" in two_rows(tmp_path, "51,Ana,Ruiz,ana@acme.example,,", "52,Ana,Ruiz,ana@acme.example,,", head=head)


def test_the_money_of_a_deal_is_never_dropped(tmp_path: Path) -> None:
    """The row that stays has no amount, and can't take one in another currency."""
    why = two_rows(tmp_path, "51,Order,Open,900,,1,USD,", "52,Order,Open,,2026-01-02,1,EUR,x",
                   head=DEALS + ",Currency,Notes", name="deals")  # fmt: skip
    assert why == "each says something of its own under 'Amount'"


def test_ids_nobody_can_follow_keep_both(tmp_path: Path) -> None:
    twins = "91001,Ana,Ruiz,ana@acme.example,,,x", "91002,Ana,Ruiz,ana@acme.example,,,"
    who = people(*twins, head=HEAD + ",Notes")

    def why(n: int, head: str, *deals: str) -> str:
        s = Shop(tmp_path / str(n), people=who, deals=people(*deals, head=DEALS + head))
        if pairs(s):
            return ""
        return dict(look(s))["contact"]

    unsure = "row 2 of deals.csv may name it by its record id, under {!r}, and nobody can tell for sure"
    assert why(1, ",Contact ID", "51,Order,Open,900,,,91002") == ""
    assert why(2, ",Contact ID", "51,Order,Open,900,,,91002", "52,Site,Open,1,,,70001") == unsure.format("Contact ID")
    assert why(3, ",Reference", "51,Order,Open,900,,,91002") == unsure.format("Reference")
    assert why(4, ",Contact Owner ID", "51,Order,Open,900,,,91002") == ""  # a colleague's number, not this person's
    assert why(5, ",Associated Ticket IDs,Parent Deal ID", "51,Order,Open,900,,,,91002") == ""  # a deal's
    assert "row 3 of deals.csv may name it" in why(6, ",Contact ID", "51,Order,Open,900,,,", "52,Site,Open,1,,,91002,extra")


def test_a_short_number_is_an_id_only_under_a_header_that_says_so(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("1,Ana,Ruiz,ana@acme.example,,,x", "2,Ana,Ruiz,ana@acme.example,,,", head=HEAD + ",Notes"),
             deals=people("51,Order,Open,900,,,2,2", head=DEALS + ",Seats,Contact ID"))  # fmt: skip
    assert s.table(s.plan().run_id, "deals")[1][-2:] == ["2", "1"]


@pytest.mark.parametrize("boss", [("92", ""), ("", "91")])
def test_someone_and_their_manager_stay_two(tmp_path: Path, boss: tuple[str, str]) -> None:
    why = two_rows(tmp_path, f"91,Ana,Ruiz,ana@acme.example,,,{boss[0]},x", f"92,Ana,Ruiz,ana@acme.example,,,{boss[1]},",
                   more=",Reports To ID,Notes")  # fmt: skip
    assert why == "one names the other by its record id"


def test_one_id_never_leads_to_two_people(tmp_path: Path) -> None:
    ana, bo = "Ana,Ruiz,ana@acme.example,,,", "Bo,Oh,bo@acme.example,,,"
    s = Shop(tmp_path, people=people(f"91,{ana}x", f"92,{ana}", f"93,{bo}x", f"92,{bo}", head=HEAD + ",Notes"),
             deals=people("51,Order,Open,900,,,92", head=DEALS + ",Contact ID"))  # fmt: skip
    p = s.plan()
    assert [why for _, why in p.blocked] == ["its record id is on another row too, which went into somebody else"]
    assert s.table(p.run_id, "deals")[1][-1] == "92"  # and that row still has it


ANA, TWICE = "Ana,Ruiz,ana@acme.example,,", ("91,Ana,Ruiz,ana@acme.example,,", "92,Ana,Ruiz,ana@acme.example,,")


@pytest.mark.parametrize(("lists", "becomes"), [
    ("Contact ID,Unsubscribed\n92,yes\n91,\n", [["91", "yes"], ["91", ""]]),  # points to people, so every row stays
    ("Contact ID,First Name,Last Name,Unsubscribed\n92,ANA,Ruiz,yes\n", [["91", "ANA", "Ruiz", "yes"]]),
    ("Contact ID,Email,Unsubscribed\n92,Ana@acme.example,yes\n", [["91", "Ana@acme.example", "yes"]]),
    ("Contact ID,Full Name,Email\n92,A. Ruiz,ana@acme.example\n", [["91", "A. Ruiz", "ana@acme.example"]]),
])  # fmt: skip
def test_a_list_about_the_person_who_goes_is_about_the_one_who_stays(tmp_path: Path, lists: str, becomes: list[list[str]]) -> None:
    s = Shop(tmp_path, people=people(*TWICE), unsubscribed=lists)
    p = s.plan()
    assert len(p.pairs) == 1 and s.table(p.run_id, "unsubscribed")[1:] == becomes


@pytest.mark.parametrize("lists", [
    "Contact ID,First Name,Last Name,Unsubscribed\n92,Bo,Oh,yes\n",  # the same number, and another person
    "Contact ID,Email,Unsubscribed\n92,bo@acme.example,yes\n",
    "Contact ID,Unsubscribed\n92,yes\n77,yes\n",  # numbers from who knows where
])  # fmt: skip
def test_a_list_that_may_be_about_somebody_else_keeps_both(tmp_path: Path, lists: str) -> None:
    s = Shop(tmp_path, people=people(*TWICE), unsubscribed=lists)
    assert look(s) == [("contact", "row 2 of unsubscribed.csv may name it by its record id, under 'Contact ID', and nobody "
                                   "can tell for sure")]  # fmt: skip


def test_a_list_of_companies_with_the_same_number_is_not_about_the_person(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people(*TWICE), companies="Record ID,Company Name\n92,Acme\n91,Birch\n")
    p = s.plan()
    assert len(p.pairs) == 1 and [r[0] for r in s.table(p.run_id)[1:]] == ["92", "91"]


def test_another_list_that_tells_them_apart_keeps_both(tmp_path: Path) -> None:
    head, ana = "Contact ID,Email,Phone Number", "ana@acme.example"
    s = Shop(tmp_path, people=people(*TWICE), more=people(f"91,{ana},212-555-0101", f"92,{ana},212-555-0102", head=head))
    assert not pairs(s) and sorted(why for _, why in look(s)) == [
        "each says something of its own under 'Phone Number'",
        "more.csv has rows about both, and one row there can't hold what they say"]  # fmt: skip
    s = Shop(tmp_path / "2", people=people(*TWICE), more=people(f"91,{ana},212-555-0101", f"92,{ana},", head=head))
    assert len(pairs(s)) == 2 and not look(s)


def test_two_deals_that_both_have_lines_stay_two(tmp_path: Path) -> None:
    deals = people("51,Order,Open,900,2026-01-02,", "52,Order,Open,900,2026-01-02,", head=DEALS)
    s = Shop(tmp_path, deals=deals, lines="Deal ID,Product\n51,Boots\n52,Gloves\n")
    assert look(s) == [("deal", "lines.csv has rows about both, and one row there can't hold what they say")]
    s = Shop(tmp_path / "one", deals=deals, lines="Deal ID,Product\n52,Boots\n52,Gloves\n")
    p = s.plan()
    assert s.table(p.run_id, "lines")[1:] == [["51", "Boots"], ["51", "Gloves"]]


def test_a_no_in_one_file_holds_in_every_file(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people(*TWICE), more=people(*TWICE))
    p = s.plan({"people-row-3": "yes", "more-row-3": "no"})
    assert [why for _, why in p.blocked] == ["you said no to the same two record ids in another file"] and not p.pairs


def test_a_yes_in_two_files_makes_one_person_of_both(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people(*TWICE), more=people(*TWICE), deals=people("51,Order,Open,9,,,92", head=DEALS + ",Contact ID"))
    p = s.plan()
    assert not p.blocked and [len(s.table(p.run_id, x)) for x in ("people", "more")] == [2, 2]
    assert s.table(p.run_id, "deals")[1][-1] == "91"


@pytest.mark.parametrize(("cell", "becomes"), [
    ("92;93", "91;93"), ("92, 93", "91, 93"), ("93 | 92", "93 | 91"), ("92,91", "91"), ("91; 92; 93", "91; 93"), ("93 92", "93 91"),
])  # fmt: skip
def test_an_id_is_followed_however_a_cell_separates_them(tmp_path: Path, cell: str, becomes: str) -> None:
    s = Shop(tmp_path, people=people(*TWICE, "93,Bo,Oh,bo@acme.example,,"),
             deals=people(f'51,Order,Open,9,,,"{cell}"', head=DEALS + ",Associated Contact IDs"))  # fmt: skip
    assert s.table(s.plan().run_id, "deals")[1][-1] == becomes


def test_a_link_with_the_id_in_it_keeps_both(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("91001,Ana,Ruiz,ana@acme.example,,", "91002,Ana,Ruiz,ana@acme.example,,"),
             deals=people("51,Order,Open,9,,,https://crm.example/contacts/91002?tab=1", head=DEALS + ",Page"))  # fmt: skip
    assert "row 2 of deals.csv may name it by its record id, under 'Page'" in look(s)[0][1]


def test_a_copy_that_lost_a_do_not_contact_is_never_made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    head = HEAD + ",Do Not Contact"
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,,", "92,Ana,Ruiz,ana@acme.example,,,yes", head=head))
    monkeypatch.setattr(csv_clean, "refuses", lambda *a: False)
    monkeypatch.setattr(csv_clean.Cleaner, "unlike", lambda *a: iter(()))
    monkeypatch.setattr(csv_clean.Cleaner, "fill", lambda *a: None)
    with pytest.raises(wb.WritebackError, match=r"1 person.s. who said not to contact them would no longer be marked"):
        s.plan("swap")
    assert not list(s.out.glob("**/clean"))


def test_a_file_never_loses_a_row_because_of_another(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,"), more=people("92,Ana,Ruiz,ana@acme.example,,"))
    assert not pairs(s) and not look(s)


# --- the answers -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("keep", "gone", "names", "why"), [
    ("people-row-2", "more-row-2", ("Ana Ruiz", "Ana Ruiz"), "a row is not in the files"),
    ("people-row-2", "people-row-9", ("Ana Ruiz", "Ana Ruiz"), "a row is not in the files"),
    ("people-row-2", "people-row-3", ("Ana Ruiz", "Bo Oh"), "the files don't say what the list said"),
])  # fmt: skip
def test_a_yes_that_fits_no_rows_is_refused(tmp_path: Path, keep: str, gone: str, names: tuple[str, str], why: str) -> None:
    ana = "Ana,Ruiz,ana@acme.example,,"
    s = Shop(tmp_path, people=people(f"91,{ana}", f"92,{ana}"), more=people(f"93,{ana}"))
    with s.desk() as d:
        c = csv_clean.Cleaner(d._files())
    assert csv_twins.Twins(c, {}).join("contacts", keep, gone, names) == why and not c.out and not c.changes


def test_a_person_is_never_joined_as_a_deal(tmp_path: Path) -> None:
    s = Shop(tmp_path, deals=people("51,Order,Open,900,,", "52,Order,Open,900,,", head=DEALS))
    with s.desk() as d:
        c = csv_clean.Cleaner(d._files())
    two = csv_twins.Twins(c, {})
    assert two.join("contacts", "deals-row-2", "deals-row-3", ("Order", "Order")) == "a row is not in the files"


def test_a_correction_that_makes_them_two_stops_the_merge(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,", "92,ana,Ruiz,,,", "93,Ana,Ruiz,ana@acme.example,,"))
    with s.desk() as d:
        c = csv_clean.Cleaner(d._files())
    assert c.correct("contacts", "people-row-3", "email", "", "bo@acme.example") is None
    why = csv_twins.Twins(c, {}).join("contacts", "people-row-2", "people-row-3", ("Ana Ruiz", "ana Ruiz"))
    assert why == "each says something of its own under 'Email'"


@pytest.mark.parametrize("ids", [True, False])
def test_a_no_is_remembered_next_month(tmp_path: Path, ids: bool) -> None:
    rows = ("Ana,Ruiz,ana@acme.example,CEO", "Ana,Ruiz,ana@acme.example,Boss")
    head = "First Name,Last Name,Email,Job Title"
    first = people(*(f"9{n},{r}" if ids else r for n, r in enumerate(rows)), head="Record ID," * ids + head)
    s = Shop(tmp_path, people=first)
    with s.desk() as d:
        d.make_lists()
        [p] = [p for p in d.proposals() if p.kind == "merge"]
        d.answer({p.id: worklist.Answer("no")})
    moved = first.splitlines()
    s.bring(people="\n".join([moved[0], *moved[:0:-1]]) + "\n")  # the same rows the other way round
    assert [p.decision for p in s.lists() if p.kind == "merge"] == ["no"]
    s.bring(people=first.replace("Boss", "Chief"))  # known by an id, it is the same person whatever the title says
    assert [p.decision for p in s.lists() if p.kind == "merge"] == (["no"] if ids else [""])


def test_the_command_line_says_what_looks_alike(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,,x", "92,Ana,Ruiz,ana@acme.example,,,y", head=HEAD + ",Notes"))
    said: list[str] = []
    assert crm_cleanup.main(["--crm", "csv", "--tenant", "acme", "--out", str(s.out), "--db",
                             str(tmp_path / "warehouse.db"), "--list"], say=said.append) == 0
    assert any("look-alikes.csv: 1 more pair(s) of rows look alike" in x for x in said)
    assert csv_desk.look_alikes(tmp_path) == 0


# --- stress ----------------------------------------------------------------------------------------------------------


def test_stress_finds_nothing_broken(capsys: pytest.CaptureFixture[str]) -> None:
    assert csv_people_stress.main(["--runs", "300"]) == 0
    assert "300 runs, 0 broke a promise" in capsys.readouterr().out


def test_the_stress_run_can_fail(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Planted: ids that named the row taken out are not followed."""
    monkeypatch.setattr(csv_twins.Twins, "_index", lambda *a: None)
    assert csv_people_stress.main(["--runs", "300"]) == 1
    assert "still names a record that is gone" in capsys.readouterr().out




# --- mistakes planted on purpose that nothing else caught ------------------------------------------------------------


def test_an_empty_list_adds_nothing(tmp_path: Path) -> None:
    row = one_row(tmp_path, "91,Ana,Ruiz,ana@acme.example,,,51,x", "92,Ana,Ruiz,ana@acme.example,,,,",
                  more=",Associated Deal IDs,Notes")  # fmt: skip
    assert row["Associated Deal IDs"] == "51"


def test_a_list_without_names_tells_nobody_apart(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,", "92,Ana,Ruiz,ana@acme.example,,"),
             calls=people("91,,spoke in May", "92,,left a message", head="Contact ID,Email,Outcome"))  # fmt: skip
    assert [r[0] for r in s.table(s.plan().run_id, "calls")[1:]] == ["91", "91"]


@pytest.mark.parametrize(("name", "rows", "head", "why"), [
    ("people", ("91,Ana,Ruiz,ana@acme.example,,,New,x", "92,Ana,Ruiz,ana@acme.example,,,Unqualified,"),
     HEAD + ",Lead Status,Notes", "one's status is 'New' and the other's 'Unqualified'"),
    ("deals", ("51,Site,Demo,900,2027-01-05,1", "52,Site,Contract,900,2027-01-05,1"), DEALS, "the stage differs"),
])  # fmt: skip
def test_a_different_stage_is_not_called_safe(tmp_path: Path, name: str, rows: tuple[str, ...], head: str, why: str) -> None:
    s = Shop(tmp_path, companies=COMPANIES, **{name: people(*rows, head=head)})
    [p] = [p for p in s.lists() if p.kind == "merge" and p.record != "company"]
    assert p.suggestion == "check first" and why in p.why


def test_a_row_that_got_its_id_in_this_plan_counts_as_that_person(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,", "92,Ana,Ruiz,ana@acme.example,,"),
             team=people("91,Ana,Ruiz,ana@acme.example,,", "90,Ana,Ruiz,ana@acme.example,,"),
             visits=people("92,Ana,Ruiz,ana@acme.example,,,came in May", "90,Ana,Ruiz,ana@acme.example,,,wants a refund",
                           head=HEAD + ",Notes"))  # fmt: skip
    assert len(pairs(s)) == 2
    plan = s.plan()
    assert [why for _, why in plan.blocked] == ["visits.csv has rows about both, and one row there can't hold what they say"]
    assert [r[0] for r in s.table(plan.run_id, "visits")[1:]] == ["91", "90"]


def test_an_id_that_took_anothers_place_is_followed_when_it_goes_too(tmp_path: Path) -> None:
    s = Shop(tmp_path, people=people("91,Ana,Ruiz,ana@acme.example,,", "92,Ana,Ruiz,ana@acme.example,,"),
             visitors=people(*(f"{i},Ana,Ruiz,ana@acme.example,," for i in (90, 91, 92))),
             late=people("90,Ana,Ruiz,ana@acme.example,,"),
             deals=people("51,Order,Open,900,,,92", head=DEALS + ",Contact ID"))  # fmt: skip
    plan = s.plan()
    assert len(plan.pairs) == 3 and s.table(plan.run_id, "deals")[1][-1] == s.table(plan.run_id, "people")[1][0] == "90"
