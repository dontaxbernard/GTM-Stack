import json
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from gtm_stack import core as guard
from gtm_stack.data import sample_data
from gtm_stack.quality import dedupe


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


def test_two_label_suffixes_and_webmail_never_merge_strangers() -> None:
    assert dedupe.base_domain("eu.acme.co.uk") == "acme.co.uk" and dedupe.base_domain("hooli.com.au") == "hooli.com.au"
    assert dedupe.base_domain("co.uk") == "co.uk" and dedupe.base_domain("Mail.GMAIL.com") is None
    rows = [{"account_id": f"a{i}", "domain": d, "name": f"N{i}", "source_ids": '{"crm": "x"}', "merged_into": None}
            for i, d in enumerate(["acme.co.uk", "globex.co.uk", "initech.com.au", "hooli.com.au", "gmail.com",
                                   "gmail.com", "uk.acme.co.uk"])]  # fmt: skip
    result = dedupe.find_duplicates(rows)
    assert [m.key() for m in result.matches] == ["a6>a0:subsidiary"] and result.unusable == 2


def test_merge_plan_applies_nothing_and_holds_no_names_or_domains() -> None:
    rows = [acc("acc-a", "alder.test"), acc("acc-b", "www.alder.test"), acc("acc-c", "alder.test", name="Other")]
    plan = dedupe.merge_plan(dedupe.find_duplicates(rows), {"acc-b": "refused"})
    assert plan == {"matches": [
        {"duplicate_id": "acc-b", "survivor_id": "acc-a", "kind": "domain_alias", "action": "safe", "crm": "refused"},
        {"duplicate_id": "acc-c", "survivor_id": "acc-a", "kind": "subsidiary", "action": "needs_review",
         "crm": "not_sent"}], "kinds": dedupe.KINDS, "already_merged": 0, "unusable": 0,
        "crm_sync": {"written": 0, "refused": 1, "failed": 0, "not_sent": 1}, "applied": False}  # fmt: skip
    assert "alder" not in json.dumps(plan).lower() and "other" not in json.dumps(plan).lower()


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


def test_duplicate_rates_now_and_after_the_safe_merges() -> None:
    ds = sample_data.generate(2000)
    now, after = dedupe.duplicate_rates(dedupe.find_duplicates(ds.tables["accounts"]), 2080, max_rate=0.01)
    assert (now.name, now.passed, now.observed, now.detail) == (
        "duplicate_rate", False, 80 / 2080, "80 duplicates in 2080 live accounts")
    assert (after.name, after.passed, after.observed, after.detail) == (
        "duplicate_rate:if_safe_merges_applied", False, 26 / 2026,
        "26 duplicates in 2026 live accounts if the 54 safe merges are approved (projected)")
    clean = dedupe.find_duplicates(sample_data.generate(2000, plants=False).tables["accounts"])
    assert all(r.passed and r.observed == 0 for r in dedupe.duplicate_rates(clean, 2000, max_rate=0.0))
    for r in dedupe.duplicate_rates(clean, 0, max_rate=1.0):
        assert (r.passed, r.observed, r.detail) == (False, 1.0, "no live accounts")


def three_matches() -> dedupe.Result:
    return dedupe.find_duplicates([acc("acc/a", "alder.test", sources={"crm": "1", "erp": "2"}), acc("acc-b", "www.alder.test"),
                                   acc("acc-c", "alder.test", name="Alder  labs"), acc("acc-d", "alder.test", "X")])


def test_sync_is_refused_and_audited_without_a_persons_yes() -> None:
    audit, crm = guard.ListAudit(), dedupe.MockCRM()
    outcome = dedupe.sync(three_matches(), guard.guarded(dedupe.POLICY, audit=audit)(crm.merge_accounts))
    assert outcome == {"acc-b": "refused", "acc-c": "refused"}  # acc-d needs review, so it is never sent
    assert crm.records == []
    assert [(r["operation"], r["decision"], r["rule_id"]) for r in audit.records] == [("merge_accounts", "deny",
                                                                                        "GG6")] * 2  # fmt: skip
    assert audit.records[0]["target"] == "https://crm.test/v1/accounts/acc%2Fa/merges"


def test_an_approved_merge_lands_once_and_a_broken_approver_is_a_no() -> None:
    audit, crm = guard.ListAudit(), dedupe.MockCRM()
    outcome = dedupe.sync(three_matches(), guard.guarded(dedupe.POLICY, audit=audit, approve=lambda a: True)(
        crm.merge_accounts))  # fmt: skip
    assert outcome == {"acc-b": "written", "acc-c": "written"}
    assert crm.records == [{"duplicate_id": "acc-b", "survivor_id": "acc/a", "kind": "domain_alias"},
                           {"duplicate_id": "acc-c", "survivor_id": "acc/a", "kind": "spelling"}]  # fmt: skip

    def broken(a: guard.Action) -> bool:
        raise RuntimeError("approval service down")

    crm2 = dedupe.MockCRM()
    outcome = dedupe.sync(three_matches(), guard.guarded(dedupe.POLICY, audit=audit, approve=broken)(
        crm2.merge_accounts))  # fmt: skip
    assert set(outcome.values()) == {"refused"} and crm2.records == []


def test_a_crm_that_says_no_is_failed_and_any_other_error_stops_the_run() -> None:
    assert set(dedupe.sync(three_matches(), lambda a, b: False).values()) == {"failed"}

    def down(a: guard.Action, b: Any) -> bool:
        raise ConnectionError("crm down")

    with pytest.raises(ConnectionError):
        dedupe.sync(three_matches(), down)


def test_hosts_come_out_of_urls_addresses_and_ports() -> None:
    for raw in ("https://www.Acme.com/about?x=1", "info@acme.com", "acme.com:443", "HTTP://acme.com#top"):
        assert dedupe.base_domain(raw) == "acme.com", raw


def test_tenants_of_a_hosting_platform_are_separate_companies() -> None:
    assert dedupe.base_domain("shop.blue.myshopify.com") == "blue.myshopify.com"
    assert dedupe.base_domain("myshopify.com") == "myshopify.com"
    assert dedupe.base_domain("shop.acme.com.pl") == "acme.com.pl" and dedupe.base_domain("x.foo.co.ke") == "foo.co.ke"
    assert dedupe.base_domain("acme.pl") == "acme.pl" and dedupe.base_domain("my.co") == "my.co"
    rows = [acc("acc-a", "blue.myshopify.com"), acc("acc-b", "red.myshopify.com", name="Red Kettle"),
            acc("acc-c", "alpha.github.io"), acc("acc-d", "beta.github.io", name="Beta Labs")]  # fmt: skip
    assert not dedupe.find_duplicates(rows).matches


@pytest.mark.parametrize(("a", "b"), [("Acme, Inc.", "ACME Inc"), ("Globex Corporation", "Globex Corp."),
                                      ("Initech LLC", "Initech"), ("Smith & Wesson Data", "Smith and Wesson Data"),
                                      ("Müller Ltd.", "MÜLLER"), ("Hooli Incorporated", "Hooli, Inc.")])  # fmt: skip
def test_punctuation_ampersand_and_legal_form_do_not_count(a: str, b: str) -> None:
    rows = [acc("acc-a", "alder.test", name=a, sources={"crm": 1, "billing": 2}), acc("acc-b", "alder.test", name=b)]
    (m,) = dedupe.find_duplicates(rows).matches
    assert (m.kind, m.action) == ("spelling", "safe")


@pytest.mark.parametrize(("a", "b"), [("Alder Labs", "Alder Labs Holdings"), ("Alder Labs", "Alder Lab"),
                                      ("Co", "Inc"), ("Alder AG", "Alder SA"), ("Alder GmbH", "Alder"),
                                      ("Alder Group", "Alder Inc"), ("Alder Inc", "Alder Ltd"),
                                      ("Alder Corporation", "Alder LLC")])  # fmt: skip
def test_a_name_that_may_be_another_company_still_needs_review(a: str, b: str) -> None:
    rows = [acc("acc-a", "alder.test", name=a, sources={"crm": 1, "billing": 2}), acc("acc-b", "alder.test", name=b)]
    (m,) = dedupe.find_duplicates(rows).matches
    assert (m.kind, m.action) == ("subsidiary", "needs_review")
