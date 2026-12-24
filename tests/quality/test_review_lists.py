"""The two lists a person works through after an import: which records, what to do, and nothing a spreadsheet runs."""

from __future__ import annotations

import csv
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.data import sample_data
from gtm_stack.quality import dedupe, review_lists


def acc(key: str, name: str, domain: str, **over: Any) -> dict[str, Any]:
    return {"account_id": key, "name": name, "domain": domain, "segment_id": "industry=x", "region": "US",
            "employees": 5, "owner_id": "o", "source_ids": '{"crm": "x"}', "merged_into": None} | over  # fmt: skip


def contact(key: str, account: str) -> dict[str, Any]:
    return {"contact_id": key, "account_id": account}


def deal(key: str, account: str) -> dict[str, Any]:
    return {"opp_id": key, "account_id": account, "amount": 5}


def lists(out: Path, accounts: list[dict[str, Any]], contacts: list[dict[str, Any]],
          deals: list[dict[str, Any]]) -> tuple[dict[str, int], list[dict[str, str]], list[dict[str, str]]]:  # fmt: skip
    found = dedupe.find_duplicates(accounts, review_lists.links(accounts, contacts, deals)[2])
    counts = review_lists.write(out, accounts, contacts, deals, found, now=datetime(2027, 1, 1, tzinfo=UTC))
    merges, fixes = (list(csv.DictReader((out / n).open(encoding="utf-8-sig", newline="")))
                     for n in (review_lists.MERGES, review_lists.FIXES))  # fmt: skip
    return counts, merges, fixes


def test_the_record_with_the_most_contacts_and_deals_is_kept_and_the_decision_is_left_to_a_person(tmp_path: Path) -> None:
    accounts = [acc("hubspot:1", "Alder", "alder.test"), acc("hubspot:2", "Alder Inc", "alder.test"),
                acc("hubspot:3", "Alder Labs", "alder.test")]  # fmt: skip
    counts, merges, fixes = lists(tmp_path, accounts, [contact("c1", "hubspot:2")], [deal("d1", "hubspot:2")])
    assert counts == {"merge": 1, "check": 1, "fix": 0} and fixes == []
    first, second = merges
    assert (first["decision"], first["suggestion"], first["keep_record_id"], first["keep_contacts"],
            first["keep_deals"], first["merge_record_id"], first["why"]) == (
        "", "merge", "hubspot:2", "1", "1", "hubspot:1", "same name and same domain")  # fmt: skip
    assert (second["suggestion"], second["merge_name"]) == ("check first", "Alder Labs")


def test_equal_links_keep_the_fuller_record_and_without_weights_the_order_is_unchanged() -> None:
    accounts = [acc("a1", "Alder", "alder.test", owner_id=None), acc("a2", "Alder", "alder.test")]
    weight = review_lists.links(accounts, [], [])[2]
    assert [m.survivor_id for m in dedupe.find_duplicates(accounts, weight).matches] == ["a2"]
    assert [m.survivor_id for m in dedupe.find_duplicates(accounts).matches] == ["a1"]


@pytest.mark.parametrize("messy", ["ALDER LABS", "alder labs"])
@pytest.mark.parametrize("first", [True, False])
def test_between_equals_the_tidier_name_is_kept_and_a_busier_or_fuller_record_still_wins(messy: str, first: bool) -> None:
    ids = ("a1", "a2") if first else ("a2", "a1")
    accounts = [acc(ids[0], messy, "alder.test"), acc(ids[1], "Alder Labs", "alder.test")]

    def kept(rows: list[dict[str, Any]], *people: dict[str, Any]) -> list[str]:
        return [m.survivor_id for m in review_lists.duplicates(rows, people, []).matches]

    assert kept(accounts) == [ids[1]]
    assert kept(accounts, contact("c1", ids[0])) == [ids[0]]
    assert kept([accounts[0], {**accounts[1], "owner_id": None}]) == [ids[0]]


@pytest.mark.parametrize("name", [None, "", "ALDER", "alder", 7])
def test_a_name_that_is_missing_or_in_one_case_is_not_a_tidy_one(name: object) -> None:
    assert review_lists.tidy(name) is (name == "")


def test_the_busiest_companies_are_fixed_first(tmp_path: Path) -> None:
    accounts = [acc(k, k, f"{k}.test", owner_id=None) for k in ("quiet", "people", "deals")]
    _, _, fixes = lists(tmp_path, accounts, [contact("c1", "people")], [deal("d1", "deals")])
    assert [(f["record_id"], f["contacts"], f["deals"]) for f in fixes] == [
        ("deals", "0", "1"), ("people", "1", "0"), ("quiet", "0", "0")]  # fmt: skip


def test_each_gap_is_named_in_the_crms_words_and_unlinked_records_are_listed(tmp_path: Path) -> None:
    counts, _, fixes = lists(tmp_path, [acc("a1", "Alder", "", employees=0, segment_id=None), acc("a2", "Birch", "b.test")],
                             [contact("c1", ""), contact("c2", "a2")], [deal("d1", "gone")])  # fmt: skip
    assert counts["fix"] == 3 and [(f["record"], f["record_id"], f["problem"]) for f in fixes] == [
        ("company", "a1", "missing: website domain, industry"),  # 0 employees is a value, not a gap
        ("contact", "c1", "not linked to a company that was read"),
        ("deal", "d1", "not linked to a company that was read")]  # fmt: skip


def test_crm_text_that_a_spreadsheet_would_run_stays_text(tmp_path: Path) -> None:
    names = ['=HYPERLINK("http://x.test")', "+1", "-1", " @SUM(A1)", "Büro, \"Süd\""]
    _, _, fixes = lists(tmp_path, [acc(f"a{i}", n, "", merged_into="x") for i, n in enumerate(names)], [], [])
    assert [f["name"] for f in fixes] == ["'" + n for n in names[:4]] + names[4:]


def test_the_lists_hold_every_planted_duplicate_and_every_kind_has_a_reason(tmp_path: Path) -> None:
    tables = sample_data.generate(2000).tables
    counts, merges, _ = lists(tmp_path, tables["accounts"], tables["contacts"], tables["opportunities"])
    assert len(merges) == counts["merge"] + counts["check"] == 80
    assert set(review_lists.WHY) == set(dedupe.KINDS)
