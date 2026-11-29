import json
from typing import Any

import dedupe
import sample_data
from hypothesis import given
from hypothesis import strategies as st


def acc(aid: str, domain: Any, name: str = "Alder Labs", sources: Any = None, merged: Any = None) -> dict[str, Any]:
    ids = json.dumps(sources if sources is not None else {"crm": aid}) if not isinstance(sources, str) else sources
    return {"account_id": aid, "domain": domain, "name": name, "source_ids": ids, "merged_into": merged}


def test_finds_exactly_the_planted_duplicates() -> None:
    ds = sample_data.generate(2000)
    result = dedupe.find_duplicates(ds.tables["accounts"])
    planted = ds.answer_key["duplicate_accounts"]
    assert len(planted) == 80
    assert {m.key() for m in result.matches} == set(planted)
    check = dedupe.score(result, planted)
    assert check.passed and check.observed == 0 and check.detail == "found 80, planted 80, 0 missing, 0 extra"
    assert {m.action for m in result.matches if m.kind == "subsidiary"} == {"needs_review"}
    assert {m.action for m in result.matches if m.kind != "subsidiary"} == {"safe"}
    assert (result.already_merged, result.unusable) == (0, 0)


def test_clean_data_has_no_duplicates() -> None:
    result = dedupe.find_duplicates(sample_data.generate(2000, plants=False).tables["accounts"])
    assert result.matches == () and dedupe.score(result, []).passed


def test_a_wrong_answer_key_fails() -> None:
    ds = sample_data.generate(200)
    result = dedupe.find_duplicates(ds.tables["accounts"])
    key = list(ds.answer_key["duplicate_accounts"])
    key[0] = key[0].rsplit(":", 1)[0] + ":wrong"  # a changed kind: 1 missing (the wrong string), 1 extra (the real one)
    check = dedupe.score(result, [*key, "acc-x>acc-y:spelling"])  # an unknown pair: 1 more missing
    assert not check.passed and check.observed == 3 and check.detail.endswith("2 missing, 1 extra")


def test_group_of_three_points_at_the_survivor_with_the_most_sources() -> None:
    rows = [acc("acc-3", "alder.test"), acc("acc-1", "www.alder.test"),
            acc("acc-2", "Alder.test", sources={"crm": 1, "product": 2})]  # fmt: skip
    keys = [m.key() for m in dedupe.find_duplicates(rows).matches]
    assert keys == ["acc-1>acc-2:domain_alias", "acc-3>acc-2:spelling"]


def test_a_tie_goes_to_the_lowest_account_id() -> None:
    rows = [acc("acc-b", "alder.test"), acc("acc-a", "alder.test", name="ALDER  labs")]
    assert [m.key() for m in dedupe.find_duplicates(rows).matches] == ["acc-b>acc-a:spelling"]


def test_a_shared_domain_with_another_name_needs_review() -> None:
    rows = [acc("acc-a", "hosting.test"), acc("acc-b", "hosting.test", name="Birch Works")]
    (m,) = dedupe.find_duplicates(rows).matches
    assert (m.kind, m.action) == ("subsidiary", "needs_review")


def test_merged_and_unusable_rows_are_counted_not_matched() -> None:
    rows = [
        acc("acc-a", "alder.test"), acc("acc-m", "alder.test", merged="acc-a"),
        acc("acc-1", ""), acc("acc-2", None), acc("acc-3", 42), acc("acc-4", "localhost"),
        acc("acc-5", "alder.test", sources="not json"), acc("acc-6", "alder.test", sources="[1, 2]"),
        acc("acc-7", "alder.test"),
    ]  # fmt: skip
    rows[-1]["source_ids"] = 7  # not text at all
    result = dedupe.find_duplicates(rows)
    assert result.matches == () and (result.already_merged, result.unusable) == (1, 7)


def test_base_domain_cleanup() -> None:
    assert dedupe.base_domain("  EU.Alder.TEST. ") == "alder.test"
    assert dedupe.base_domain("alder.test") == "alder.test"
    assert dedupe.base_domain(" . ") is None
    assert dedupe.base_domain(None) is None and dedupe.base_domain("") is None


def test_merge_plan_applies_nothing_and_holds_no_names_or_domains() -> None:
    rows = [acc("acc-a", "alder.test"), acc("acc-b", "www.alder.test")]
    plan = dedupe.merge_plan(dedupe.find_duplicates(rows))
    assert plan == {"matches": [{"duplicate_id": "acc-b", "survivor_id": "acc-a", "kind": "domain_alias",
                                 "action": "safe"}], "kinds": dedupe.KINDS, "already_merged": 0, "unusable": 0,
                    "applied": False}  # fmt: skip
    assert "alder" not in json.dumps(plan).lower()


label = st.text("abcdefghijklmnopqrstuvwxyz0123456789", min_size=1, max_size=12)


words = st.lists(st.text("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=1, max_size=8), min_size=1,
                 max_size=4)  # fmt: skip


@given(a=label, b=label, parts=words)
def test_recased_name_and_www_prefix_always_match_as_safe_alias(a: str, b: str, parts: list[str]) -> None:
    name, variant = " ".join(parts), "  ".join(parts).upper()  # ASCII only: casefold is not a round trip for all text
    rows = [acc("acc-a", f"{a}.{b}", name=name, sources={"crm": 1, "product": 2}),
            acc("acc-b", f"www.{a}.{b}", name=variant)]  # fmt: skip
    (m,) = dedupe.find_duplicates(rows).matches
    assert (m.survivor_id, m.kind, m.action) == ("acc-a", "domain_alias", "safe")
