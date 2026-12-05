"""List checks before outreach: stale contacts (warn after 90 days, refuse after 180) and one company's share."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from gtm_stack import outbound
from gtm_stack.outbound import lists

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)  # a frozen clock: every age below is exact


def verified(days: float | None) -> dict[str, Any]:
    at = None if days is None else (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"contact_id": f"c-{days}", "last_verified_at": at}


# --- stale contacts -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("days, warned", [(0, False), (89, False), (90, False), (90.9, False), (91, True),
                                          (180, True), (180.9, True)])  # fmt: skip
def test_warn_after_90_days_and_pass_through_180(days: float, warned: bool) -> None:
    got = lists.check_staleness([verified(days)], now=NOW)
    assert got.warned == ((f"c-{days}",) if warned else ()) and got.stale == ()


@pytest.mark.parametrize("days", [181, 400, None])
def test_refuse_after_180_days_or_never_verified(days: int | None) -> None:
    with pytest.raises(lists.StaleList) as err:
        lists.check_staleness([verified(10), verified(days)], now=NOW)
    assert str(err.value) == (f"1 contact(s) not verified in 180 days (c-{days}): verify them, or override with "
                              "allow_stale")  # fmt: skip


@pytest.mark.parametrize("value", ["not a time", "2026-12-01T00:00:00", 20261201])
def test_an_unreadable_or_zoneless_time_counts_as_never(value: Any) -> None:
    with pytest.raises(lists.StaleList):
        lists.check_staleness([{"contact_id": "c1", "last_verified_at": value}], now=NOW)
    assert lists.age_days(value, NOW) is None


def test_the_override_lets_stale_contacts_through_and_names_them() -> None:
    got = lists.check_staleness([verified(200), verified(100), verified(None)], now=NOW, allow_stale=True)
    assert got == lists.Staleness(("c-100",), ("c-200", "c-None"))


def test_a_refusal_names_at_most_ten_ids_and_counts_all() -> None:
    contacts = [{"contact_id": f"c{i:02d}", "last_verified_at": None} for i in range(12)]
    with pytest.raises(lists.StaleList, match=r"^12 contact\(s\) .*c09 and 2 more\)"):
        lists.check_staleness(contacts, now=NOW)


def test_the_boundaries_can_be_set() -> None:
    assert lists.check_staleness([verified(31)], now=NOW, warn_days=30, refuse_days=60).warned == ("c-31",)
    with pytest.raises(lists.StaleList):
        lists.check_staleness([verified(61)], now=NOW, warn_days=30, refuse_days=60)


# --- one company's share --------------------------------------------------------------------------------------------


def domains(crowd: int, total: int, company: str = "acme.example") -> list[str | None]:
    out: list[str | None] = [f"eu.{company}" if i % 2 else company for i in range(crowd)]
    return out + [f"co{i}.example" for i in range(total - crowd)]


@pytest.mark.parametrize("crowd, total, warned, over", [
    (2, 20, False, False), (3, 20, True, False), (4, 20, True, False), (5, 20, True, True),
    (10, 100, False, False), (11, 100, True, False), (20, 100, True, False), (21, 100, True, True),
    (2, 5, False, False), (4, 5, True, False), (5, 5, True, True),
])  # fmt: skip
def test_warn_over_10_percent_and_drop_over_20_percent(crowd: int, total: int, warned: bool, over: bool) -> None:
    got = lists.check_domain_concentration(domains(crowd, total))
    assert got.base == max(total, 20) and got.cap == got.base // 5
    assert got.warned == (("acme.example",) if warned else ()) and got.over == (("acme.example",) if over else ())


def test_webmail_and_missing_domains_belong_to_no_company() -> None:
    got = lists.check_domain_concentration(["gmail.com"] * 10 + [None, ""] * 5)
    assert got.warned == () and got.over == ()


# --- in the outbound run --------------------------------------------------------------------------------------------


def table(n_crowd: int, n_other: int, *, stale: set[int] | None = None) -> dict[str, list[dict[str, Any]]]:
    accounts, contacts, signals = [], [], []
    for i in range(n_crowd + n_other):
        aid = f"a{i:02d}"
        accounts.append({"account_id": aid, "domain": f"{aid}.acme.example" if i < n_crowd else f"{aid}.test",
                         "name": f"Acme {aid}", "owner_id": "rep-01", "merged_into": None})  # fmt: skip
        days = 200 if i in (stale or set()) else 10
        contacts.append({**verified(days), "contact_id": f"c{i:02d}", "account_id": aid, "seniority": "vp",
                         "role": "CFO", "email_hash": "0" * 64})  # fmt: skip
        signals.append({"signal_id": f"s{i:02d}", "account_id": aid, "kind": "funding", "strength": 1.0 - i / 100,
                        "seen_at": verified(1)["last_verified_at"], "source": "test"})  # fmt: skip
    return {"signals": signals, "accounts": accounts, "contacts": contacts, "opportunities": [], "touches": []}


def build(t: dict[str, list[dict[str, Any]]], **kw: Any) -> outbound.Result:
    return outbound.build_leads(t, lambda action, domain: {"headcount": 100, "funding_stage": "series_a"}, now=NOW,
                                **kw)  # fmt: skip


def test_a_crowded_company_keeps_only_its_best_scored_leads() -> None:
    r = build(table(6, 14))
    assert r.counts["crowded"] == 2 and r.counts["qualified"] == 18
    kept = sorted(lead.account_id for lead in r.leads if lead.account_id < "a06")
    assert len(kept) == 4
    assert r.warnings == ("accounts a00, a01, a02, a03, a04, a05: one company, over 10% of the list",)
    assert sum(v for k, v in r.counts.items() if k != "signals") == r.counts["signals"]


def test_a_stale_contact_refuses_the_run_unless_overridden() -> None:
    with pytest.raises(lists.StaleList, match=r"\(c03\)"):
        build(table(0, 10, stale={3}))
    r = build(table(0, 10, stale={3}), allow_stale=True)
    assert len(r.leads) == 10 and r.warnings == ("contact c03 not verified in 180 days, sent by override",)
    t = table(0, 10)
    t["contacts"][4]["last_verified_at"] = verified(120)["last_verified_at"]
    assert build(t).warnings == ("contact c04 verified more than 90 days ago",)
