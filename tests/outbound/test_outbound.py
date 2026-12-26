import json
import re
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from gtm_stack import core as guard
from gtm_stack import enrichment, outbound
from gtm_stack import evals as ev
from gtm_stack.data import sample_data

NOW = sample_data.AS_OF
ROOT = Path(__file__).resolve().parents[2]


def ts(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sig(sid: str = "s1", aid: str | None = "a1", strength: Any = 1.0, kind: Any = "funding", seen: Any = None) -> dict[str, Any]:
    return {"signal_id": sid, "account_id": aid, "kind": kind, "strength": strength,
            "seen_at": ts(1) if seen is None else seen, "source": "test"}


def acc(aid: str = "a1", owner: Any = "rep-01", merged: Any = None) -> dict[str, Any]:
    return {"account_id": aid, "domain": f"{aid}.test", "name": f"Acme {aid}", "owner_id": owner, "merged_into": merged}


def con(cid: str, aid: str = "a1", seniority: Any = "vp", role: Any = "CFO") -> dict[str, Any]:
    return {"contact_id": cid, "account_id": aid, "seniority": seniority, "role": role, "email_hash": "0" * 64,
            "last_verified_at": ts(10)}


def tables(**kw: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    base: dict[str, list[dict[str, Any]]] = {"signals": [sig()], "accounts": [acc()], "contacts": [con("c1")],
                                            "opportunities": [], "touches": []}
    base.update(kw)
    return base


def good(headcount: int = 100, stage: str = "series_a") -> Any:
    return lambda action, domain: {"headcount": headcount, "funding_stage": stage}


def run(t: Mapping[str, Any], enrich: Any = None) -> outbound.Result:
    return outbound.build_leads(t, enrich or good(), now=NOW)


def full(n: int = 2000, plants: bool = True) -> tuple[sample_data.Dataset, outbound.Result]:
    ds = sample_data.generate(n, plants=plants)
    return ds, run(ds.tables, enrichment.MockEnrichment().company)


# --- the sample ---------------------------------------------------------------------------------------------------


def test_planted_sample_gives_the_expected_answers() -> None:
    ds, r = full()
    assert set(r.stale) == set(ds.answer_key["stale_signals"]) and r.checks[0].observed == len(r.stale)
    assert dict(r.counts) == {"signals": 2000, "invalid_signal": 0, "stale": 100, "superseded": 0,
                              "unknown_account": 0, "merged": 0, "suppressed": 760, "below_threshold": 878,
                              "not_enriched": 37, "bad_enrichment": 0, "recently_touched": 2, "no_contact": 0, "crowded": 0,
                              "qualified": 223}
    assert sum(v for k, v in r.counts.items() if k != "signals") == r.counts["signals"]
    assert r.lookups == 1140 and r.checks[1].passed
    unowned = set(ds.answer_key["missing_owner"])
    routed = [lead for lead in r.leads if lead.account_id in unowned]
    assert len(routed) == 4 and all(lead.owner_source == "round_robin" and lead.owner_id for lead in routed)
    assert [lead.account_id for lead in r.leads] == sorted(lead.account_id for lead in r.leads)


def test_clean_sample_has_no_stale_signals_or_round_robin() -> None:
    _, r = full(plants=False)
    assert not r.stale and r.checks[0].passed and r.leads
    assert all(lead.owner_source == "crm" for lead in r.leads)


# --- signals ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [sig(sid=""), sig(aid=None), sig(kind="rumour"), sig(strength=1.5),
                                 sig(strength=-0.1), sig(strength=True), sig(strength="0.9")])
def test_invalid_signals_are_counted_not_used(bad: dict[str, Any]) -> None:
    r = run(tables(signals=[bad]))
    assert r.counts["invalid_signal"] == 1 and not r.leads


def test_freshness_uses_the_shared_rule() -> None:
    signals = [sig("s1", "a1", seen="not a date"), sig("s2", "a2", seen="2026-11-01T00:00:00"),
               sig("s3", "a3", seen="2026-11-01"), sig("s4", "a4", seen=ts(91))]
    r = run(tables(signals=signals, accounts=[acc(a) for a in ("a1", "a2", "a3", "a4")],
                   contacts=[con(f"c{a}", a) for a in ("a1", "a2", "a3", "a4")]))
    assert r.stale == ("s1", "s2", "s4") and r.checks[0].observed == 3
    assert [lead.signal_id for lead in r.leads] == ["s3"]  # a bare date is UTC midnight, as in quality.checks


def test_strongest_fresh_signal_wins_and_ties_take_the_lowest_id() -> None:
    signals = [sig("s1", strength=1.0, seen=ts(200)), sig("s3", strength=0.9), sig("s2", strength=0.9),
               sig("s4", strength=0.5)]
    r = run(tables(signals=signals))
    assert r.leads[0].signal_id == "s2" and r.counts["superseded"] == 2 and r.counts["stale"] == 1


# --- accounts and suppression -------------------------------------------------------------------------------------


def test_unknown_and_merged_accounts_are_counted() -> None:
    r = run(tables(signals=[sig("s1", "nope"), sig("s2", "a2")], accounts=[acc(), acc("a2", merged="a1")]))
    assert r.counts["unknown_account"] == 1 and r.counts["merged"] == 1 and not r.leads


def test_customers_and_open_deals_are_suppressed_but_lost_deals_are_not() -> None:
    opps: list[dict[str, Any]] = [{"account_id": "a1", "stage": "closed", "outcome": "won"},
            {"account_id": "a2", "stage": "proposal", "outcome": None},
            {"account_id": "a3", "stage": "closed", "outcome": "lost"}]
    ids = ("a1", "a2", "a3")
    r = run(tables(signals=[sig(f"s{a}", a) for a in ids], accounts=[acc(a) for a in ids],
                   contacts=[con(f"c{a}", a) for a in ids], opportunities=opps))
    assert r.counts["suppressed"] == 2 and [lead.account_id for lead in r.leads] == ["a3"]


# --- enrichment ---------------------------------------------------------------------------------------------------


def test_enrichment_misses_and_bad_responses_are_counted() -> None:
    answers: dict[str, Any] = {"a1.test": None, "a2.test": {"headcount": -1, "funding_stage": "seed"},
                               "a3.test": {"headcount": True, "funding_stage": "seed"},
                               "a4.test": {"headcount": "9", "funding_stage": "seed"},
                               "a5.test": {"headcount": 100, "funding_stage": "ipo"}, "a6.test": ["not", "a map"]}
    ids = [f"a{i}" for i in range(1, 7)]
    r = run(tables(signals=[sig(f"s{a}", a) for a in ids], accounts=[acc(a) for a in ids]),
            lambda action, domain: answers[domain])
    assert r.counts["not_enriched"] == 1 and r.counts["bad_enrichment"] == 5 and r.lookups == 6
    assert not r.checks[1].passed and r.checks[1].observed == 1.0


def test_null_rate_fails_with_no_lookups() -> None:
    r = run(tables(signals=[]))
    assert r.lookups == 0 and not r.checks[1].passed


def test_mock_enrichment_is_deterministic_and_misses_some_domains() -> None:
    mock, action = enrichment.MockEnrichment(), guard.Action("enrichment", "company_lookup", "GET", "https://e.test")
    answers = [mock.company(action, f"d{i}.test") for i in range(200)]
    assert answers == [mock.company(action, f"d{i}.test") for i in range(200)]
    assert any(a is None for a in answers)
    found = [a for a in answers if a is not None]
    assert all(10 <= a["headcount"] <= 5000 and a["funding_stage"] in enrichment.STAGES for a in found)


def test_enrichment_through_the_guard_is_an_audited_read_without_the_domain() -> None:
    audit = guard.ListAudit()
    enrich = guard.guarded(outbound.POLICY, audit=audit)(enrichment.MockEnrichment().company)
    run(tables(accounts=[acc() | {"domain": "a&b.test"}]), enrich)
    assert audit.records and all(r["decision"] == "allow" and r["rule_id"] == "GG5" for r in audit.records)
    assert all("?" not in r["target"] and "a&b" not in r["target"] for r in audit.records)


# --- score --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("strength", "headcount", "stage", "points"), [
    (1.0, 10, "none", 60), (0.98, 10, "none", 59), (0.575, 10, "series_a", 50), (0.325, 10, "none", 20), (0.5, 49, "seed", 30), (0.5, 50, "seed", 55),
    (0.5, 1000, "series_b", 70), (0.5, 1001, "series_c", 30), (0.0, 100, "series_a", 40),
])  # fmt: skip
def test_score_boundaries(strength: float, headcount: int, stage: str, points: int) -> None:
    assert outbound.score(strength, {"headcount": headcount, "funding_stage": stage}) == points


def test_a_score_under_60_is_below_threshold() -> None:
    r = run(tables(signals=[sig(strength=0.5)]), good(headcount=5000, stage="none"))
    assert r.counts["below_threshold"] == 1 and r.lookups == 1 and not r.leads


# --- contact ------------------------------------------------------------------------------------------------------


def test_most_senior_untouched_contact_wins() -> None:
    contacts = [con("c1", seniority="manager"), con("c4", seniority="vp"), con("c3", seniority="vp"),
                con("c2", seniority="director"), con("c0", seniority=None), con("c9", seniority="intern")]
    touches: list[dict[str, Any]] = [{"contact_id": "c3", "at": ts(5)}, {"contact_id": "c4", "at": ts(31)}, {"contact_id": None, "at": ts(1)}]
    r = run(tables(contacts=contacts, touches=touches))
    assert r.leads[0].contact_id == "c4"  # c3 is the senior tie-winner but was emailed 5 days ago
    r = run(tables(contacts=[con("c0", seniority=None), con("c9", seniority="intern")]))
    assert r.leads[0].contact_id == "c0"


def test_all_touched_and_no_contacts_are_counted() -> None:
    r = run(tables(touches=[{"contact_id": "c1", "at": ts(2)}]))
    assert r.counts["recently_touched"] == 1 and not r.leads
    for bad in ("garbled", "2026-11-28T00:00:00", None):  # an unreadable time counts as recent: fail closed
        assert run(tables(touches=[{"contact_id": "c1", "at": bad}])).counts["recently_touched"] == 1
    r = run(tables(contacts=[]))
    assert r.counts["no_contact"] == 1 and not r.leads


# --- routing ------------------------------------------------------------------------------------------------------


def test_round_robin_is_deterministic_and_skips_empty_owners() -> None:
    ids = ("a1", "a2", "a3", "a4")
    accounts = [acc("a1", owner=None), acc("a2", owner=""), acc("a3", owner=None), acc("a4", owner="rep-09"),
                acc("a5", owner="rep-02"), acc("a6", owner="rep-99", merged="a5")]
    r = run(tables(signals=[sig(f"s{a}", a) for a in ids], accounts=accounts, contacts=[con(f"c{a}", a) for a in ids]))
    assert [(lead.owner_id, lead.owner_source) for lead in r.leads] == [
        ("rep-02", "round_robin"), ("rep-09", "round_robin"), ("rep-02", "round_robin"), ("rep-09", "crm")]


def test_no_reps_leaves_the_lead_unassigned() -> None:
    r = run(tables(accounts=[acc(owner=None)]))
    assert r.leads[0].owner_id is None and r.leads[0].owner_source == "unassigned"


# --- copy ---------------------------------------------------------------------------------------------------------


def case(name: str = "Acme") -> Any:
    return ev.Case("a1", {"account": name, "kind": "funding", "role": "CFO"}, {})


def failing(output: Any) -> set[str]:
    return {c.name for c in ev.deterministic(output, case(), outbound.COPY_CHECKS) if not c.passed}


def test_generated_copy_passes_and_an_empty_role_reads_naturally() -> None:
    for kind in sample_data.SIGNAL_KINDS:
        assert not failing(outbound.write_sequence({"account": "Acme", "kind": kind, "role": "CFO"}))
    (own,) = outbound.fill([(0, "Hi {account}", "As {role}, you would know.")], "Acme", None)
    assert own["body"] == "As a leader there, you would know."


def steps(*overrides: dict[str, Any]) -> dict[str, Any]:
    out = outbound.write_sequence({"account": "Acme", "kind": "hiring", "role": "CFO"})
    for i, o in enumerate(overrides):
        out["steps"][i].update(o)
    return out


@pytest.mark.parametrize(("output", "names"), [
    ({"steps": steps()["steps"][:2]}, {"copy_shape"}),
    (steps({}, {"day": 0}), {"copy_shape"}),
    (steps({"day": 1}), {"copy_shape"}),
    (steps({"day": "0"}), {"copy_shape"}),
    (steps({"subject": "Acme " + "x" * 66}), {"copy_shape"}),
    (steps({"body": ""}), {"copy_shape"}),
    (steps({"body": "Acme " + "y" * 696}), {"copy_shape"}),
    (steps({}, {"body": "Hi {acount}"}), {"copy_filled"}),
    (steps({"subject": "Hello", "body": "Hi there"}), {"copy_personal"}),
    (steps({}, {}, {"body": "write to x@y.test"}), {"copy_safe"}),
    (steps({}, {"body": "see HTTP://x.test"}), {"copy_safe"}),
    (steps({"subject": "Acme\nBcc: all"}), {"copy_safe"}),
    ({"steps": "nope"}, {"copy_shape", "copy_filled", "copy_personal", "copy_safe"}),
    ({"steps": [{"day": 0}, {}, {}]}, {"copy_shape", "copy_filled", "copy_personal", "copy_safe"}),
    ({"steps": ["a", "b", "c"]}, {"copy_shape", "copy_filled", "copy_personal", "copy_safe"}),
])  # fmt: skip
def test_each_copy_check_catches_its_problem(output: Any, names: set[str]) -> None:
    assert failing(output) == names


def test_copy_personal_fails_on_an_empty_name() -> None:
    result = outbound.copy_personal(steps(), case(""))
    assert not result.passed


def test_check_copy_runs_on_a_lead() -> None:
    _, r = full(200)
    lead = r.leads[0]
    assert all(c.passed for c in outbound.check_copy(lead, "Acme " + lead.account_id) if c.name != "copy_personal")


@given(st.lists(st.sampled_from(sample_data.WORDS + sample_data.SUFFIXES), min_size=1, max_size=4),
       st.sampled_from(sample_data.SIGNAL_KINDS), st.sampled_from((*sample_data.ROLES, None)))
def test_any_sample_style_name_gives_copy_that_passes(words: list[str], kind: str, role: str | None) -> None:
    name = " ".join(w.title() for w in words)
    output = outbound.write_sequence({"account": name, "kind": kind, "role": role})
    assert not [c for c in ev.deterministic(output, case(name), outbound.COPY_CHECKS) if not c.passed]


# --- CRM sync and plan --------------------------------------------------------------------------------------------


def leads() -> tuple[outbound.Lead, ...]:
    return full(200)[1].leads


def test_sync_without_a_person_refuses_and_audits_every_write() -> None:
    audit, crm, ls = guard.ListAudit(), outbound.MockCRM(), leads()
    synced = outbound.sync(ls, guard.guarded(outbound.POLICY, audit=audit)(crm.enroll_sequence))
    assert synced == outbound.Synced(0, len(ls)) and not crm.records
    assert len(audit.records) == len(ls)
    assert all(r["decision"] == "deny" and r["rule_id"] == "GG6" for r in audit.records)
    assert audit.records[0]["target"] == f"https://crm.test/v1/accounts/{ls[0].account_id}/sequence-enrollments"


def test_an_approved_write_lands_once_and_a_broken_approver_is_a_no() -> None:
    crm, ls = outbound.MockCRM(), leads()
    enroll = guard.guarded(outbound.POLICY, audit=guard.ListAudit(), approve=lambda a: True)(crm.enroll_sequence)
    assert outbound.sync(ls, enroll) == outbound.Synced(len(ls), 0)
    assert [r["account_id"] for r in crm.records] == [lead.account_id for lead in ls]
    assert set(crm.records[0]) == {"account_id", "contact_id", "owner_id", "steps"}

    def broken(action: guard.Action) -> bool:
        raise RuntimeError("approval service down")

    crm = outbound.MockCRM()
    enroll = guard.guarded(outbound.POLICY, audit=guard.ListAudit(), approve=broken)(crm.enroll_sequence)
    assert outbound.sync(ls, enroll) == outbound.Synced(0, len(ls)) and not crm.records


def test_plan_is_never_applied_and_carries_no_contact_or_company_data() -> None:
    _, r = full(200)
    doc = outbound.plan(r, outbound.Synced(0, len(r.leads)))
    text = json.dumps(doc)
    assert doc["applied"] is False and doc["crm_sync"] == {"written": 0, "refused": len(r.leads)}
    assert set(doc["counts"]) == {"signals", *outbound.COUNTS}
    assert not any(word in text for word in ("email_hash", "domain", "headcount", "funding_stage"))
    assert not re.search(r"[0-9a-f]{64}", text)


# --- n8n ----------------------------------------------------------------------------------------------------------


def test_n8n_file_is_the_two_node_schedule_from_the_spec() -> None:
    wf = json.loads((ROOT / "src/gtm_stack/outbound/n8n/signal-outbound.json").read_text())
    nodes = {n["name"]: n for n in wf["nodes"]}
    assert len(nodes) == len(wf["nodes"]) == 2 and wf["active"] is False
    trigger, command = nodes["Every morning at 06:00"], nodes["Run the outbound step"]
    assert (trigger["type"], trigger["typeVersion"]) == ("n8n-nodes-base.scheduleTrigger", 1.2)
    assert trigger["parameters"] == {"rule": {"interval": [{"field": "days", "triggerAtHour": 6}]}}
    assert (command["type"], command["typeVersion"]) == ("n8n-nodes-base.executeCommand", 1)
    assert command["parameters"] == {"command": 'cd "$GTM_STACK_DIR" && make outbound'}
    assert wf["connections"] == {trigger["name"]: {"main": [[{"node": command["name"], "type": "main", "index": 0}]]}}
    assert "credentials" not in json.dumps(wf)
    makefile = (ROOT / "Makefile").read_text()
    assert "\noutbound:\n\t$(PY) -m gtm_stack.cli.demo --out out --only outbound\n" in makefile
    assert makefile.split("export PYTHONPATH := ", 1)[1].splitlines()[0] == "src"
