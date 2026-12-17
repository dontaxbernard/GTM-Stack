import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from gtm_stack import crm
from gtm_stack.cli import outbound_run
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from tests.connections.test_integrations import APOLLO_OK, ENV, Fake, on

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
SYNC = "`make crm-sync CRM=hubspot MAPPING=<your mapping file>`"
LONG = "Northwind Regional Agricultural Equipment Cooperative Holdings"  # pushes a subject past 70 characters


def day(n: float) -> str:
    return (NOW - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%SZ")


def company(imp: crm.Import, i: str, name: str, *, signal: str | None = None, verified: str | None = None) -> None:
    crm.add_account(imp, i, name=name, website=f"https://www.{i}.example", industry="Software", employees=None,
                    region=None, owner="7", signals={"funding": signal, "hiring": None})  # fmt: skip
    crm.add_contact(imp, f"{i}1", account=i, email=f"rep@{i}.example", role="VP Sales", verified=verified)


def synced(out: Path, *, stale_contact: bool = False, at: datetime = NOW, signals: bool = True) -> None:
    """A warehouse as `make crm-sync` leaves it: one good full run, one account later deleted in the CRM."""
    imp = crm.Import("hubspot")
    company(imp, "acme", "Acme", signal=day(5) if signals else None, verified=day(10))
    company(imp, "gone", "Gone Co", signal=day(2) if signals else None, verified=day(10))
    company(imp, "quiet", "Quiet Co", verified=day(10))  # no signal: never a lead
    company(imp, "north", LONG, signal=day(1) if signals else None, verified=day(10))
    if stale_contact:
        company(imp, "old", "Old Co", signal=day(3))  # its contact has no verified date
    path = out / "crm" / "hubspot"
    path.mkdir(parents=True)
    conn = warehouse.connect(path / "warehouse.db")
    warehouse.migrate(conn)
    sync.run(conn, "hubspot", lambda since, sink: imp, clock=lambda: at)
    with conn:
        conn.execute("UPDATE accounts SET deleted_in_crm_at = ? WHERE account_id = 'hubspot:gone'", (day(1),))
    conn.close()


def enrichment_on(out: Path) -> Fake:
    conn = warehouse.connect(out / "warehouse.db")
    warehouse.migrate(conn)
    on(conn, "apollo", Fake(APOLLO_OK))
    conn.close()
    return Fake(APOLLO_OK)


def run(out: Path, fake: Fake, *args: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = outbound_run.main(["--crm", "hubspot", "--out", str(out), "--tenant", "acme", *args], env=ENV,
                             transport=fake, say=lines.append, clock=lambda: NOW)  # fmt: skip
    return code, lines


RUN = NOW.strftime("%Y%m%dT%H%M%S%fZ")


def health(out: Path) -> dict[str, Any]:
    return dict(json.loads((out / "health" / "outbound-run-hubspot-latest.json").read_text(encoding="utf-8")))


def test_leads_come_from_the_synced_crm_and_nothing_is_sent_or_written(tmp_path: Path) -> None:
    synced(tmp_path)
    fake = enrichment_on(tmp_path)
    code, lines = run(tmp_path, fake, "--paid-lookups")
    plan = json.loads((tmp_path / "outbound" / "hubspot" / "plan.json").read_text(encoding="utf-8"))
    assert code == 0 and lines == [
        "outbound-run: hubspot: 2 signals, 1 leads, nothing enrolled or sent",  # not the deleted account's
        "  left out: account hubspot:north: its sequence fails the copy checks",
        f"outbound-run: plan written to {tmp_path / 'outbound' / 'hubspot' / 'runs' / RUN / 'plan.json'} "
        f"(and {tmp_path / 'outbound' / 'hubspot' / 'plan.json'})"]
    # Each run keeps its own copy; plan.json beside runs/ is the latest one.
    assert json.loads((tmp_path / "outbound" / "hubspot" / "runs" / RUN / "plan.json").read_text(encoding="utf-8")) == plan
    (lead,) = plan["leads"]
    # Apollo: 240 people, Series B -> 25 + 15 fit points; the signal at the mapped strength adds 48.
    assert (lead["account_id"], lead["contact_id"], lead["score"], lead["owner_id"]) == (
        "hubspot:acme", "hubspot:acme1", 88, "hubspot:owner:7")
    assert plan["applied"] is False and plan["crm_sync"] == {"written": 0, "refused": 0}
    assert plan["copy_failed"] == ["hubspot:north"] and plan["made_at"] == "2026-12-06T12:00:00Z"
    assert lead["signal_seen_at"] == day(5) and plan["counts"]["qualified"] == 1
    assert plan["counts"]["copy_failed"] == 1
    assert "@" not in json.dumps(plan) and "Acme" not in "\n".join(lines)
    # Two paid lookups (acme, north); the deleted account is never looked up. Only reads left the machine.
    assert [r.method for r in fake.sent] == ["GET", "GET"]
    assert health(tmp_path)["ok"] is True


def test_without_paid_lookups_only_cached_companies_are_scored(tmp_path: Path) -> None:
    synced(tmp_path)
    fake = enrichment_on(tmp_path)
    code, lines = run(tmp_path, fake)
    assert code == 0 and fake.sent == []
    assert lines[:3] == ["outbound-run: hubspot: 2 signals, 0 leads, nothing enrolled or sent",
                         "  stopped at: not_enriched 2",
                         "  enrichment: 2 lookups not sent, 0 failed; cached answers only, ARGS=--paid-lookups "
                         "sends them (paid)"]
    assert run(tmp_path, fake, "--paid-lookups")[0] == 0 and len(fake.sent) == 2
    assert run(tmp_path, fake)[1][0].endswith(" 1 leads, nothing enrolled or sent")  # now cached: no new lookup
    assert len(fake.sent) == 2


def test_a_provider_that_fails_or_hits_its_limit_is_reported(tmp_path: Path) -> None:
    synced(tmp_path)
    enrichment_on(tmp_path)
    code, lines = run(tmp_path, Fake({}), "--paid-lookups")  # every lookup answers 404
    assert code == 0 and "  enrichment: 0 lookups not sent, 2 failed" in lines


def test_a_contact_never_verified_refuses_the_list_unless_overridden(tmp_path: Path) -> None:
    synced(tmp_path, stale_contact=True)
    fake = enrichment_on(tmp_path)
    code, lines = run(tmp_path, fake, "--paid-lookups")
    assert code == 1 and lines == ["outbound-run: refused: 1 contact(s) not verified in 180 days (hubspot:old1): "
                                   "name the field holding each contact's verified date (verified_at) in the "
                                   "mapping file, or add ARGS=--allow-stale"]  # fmt: skip
    assert not (tmp_path / "outbound").exists() and health(tmp_path)["ok"] is False
    assert fake.sent == []  # refused before any paid lookup
    code, lines = run(tmp_path, fake, "--paid-lookups", "--allow-stale")
    assert code == 0 and "  warning: contact hubspot:old1 not verified in 180 days, sent by override" in lines


@pytest.mark.parametrize(("setup", "message"), [
    (lambda out: None, f"no hubspot sync yet: run {SYNC} first"),
    (lambda out: synced(out, at=NOW - timedelta(hours=25)),
     f"the last good hubspot sync is older than 24 hours (or there is none): run {SYNC} and check it passes"),
    (lambda out: synced(out, signals=False),
     "no buying signals in the synced hubspot data: name your signal date fields (funding_at, hiring_at, "
     f"usage_at, onchain_at) in the mapping file, then run {SYNC} (runbook section 3b)"),
    (synced, "no enrichment provider is on: connect one with `make integrations`"),
])  # fmt: skip
def test_the_run_is_refused_with_what_to_do(tmp_path: Path, setup: Any, message: str) -> None:
    setup(tmp_path)
    code, lines = run(tmp_path, Fake({}))
    assert code == 1 and lines == [f"outbound-run: refused: {message}"]
    assert not (tmp_path / "outbound").exists()


def test_a_sync_that_never_finished_well_is_no_source(tmp_path: Path) -> None:
    synced(tmp_path)
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    with conn:
        conn.execute("UPDATE crm_sync_runs SET status = 'failed'")
    conn.close()
    assert run(tmp_path, enrichment_on(tmp_path))[1] == [
        "outbound-run: refused: the last good hubspot sync is older than 24 hours (or there is none): run "
        f"{SYNC} and check it passes"]


def test_tables_leave_out_what_the_crm_deleted_and_refuse_a_missing_sync(tmp_path: Path) -> None:
    path = tmp_path / "crm" / "hubspot" / "warehouse.db"
    with pytest.raises(outbound_run.Refused, match="no hubspot sync yet"):
        outbound_run.tables(path, "hubspot", now=NOW, max_age=timedelta(hours=24))
    synced(tmp_path)
    got = outbound_run.tables(path, "hubspot", now=NOW, max_age=timedelta(hours=24))
    assert sorted(a["account_id"] for a in got["accounts"]) == ["hubspot:acme", "hubspot:north", "hubspot:quiet"]
    assert len(got["signals"]) == 2 and got["touches"] == []  # the deleted account's signal is left out
    with pytest.raises(outbound_run.Refused, match="older than 1 hours"):
        outbound_run.tables(path, "hubspot", now=NOW + timedelta(hours=2), max_age=timedelta(hours=1))


def test_paid_lookups_go_only_to_companies_that_could_become_leads(tmp_path: Path) -> None:
    synced(tmp_path)
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    with conn:  # acme's only contact is gone: no lead whatever it scores, so it is not worth paying for
        conn.execute("UPDATE contacts SET deleted_in_crm_at = ? WHERE account_id = 'hubspot:acme'", (day(1),))
    conn.close()
    fake = enrichment_on(tmp_path)
    code, lines = run(tmp_path, fake, "--paid-lookups")
    assert code == 0 and [urlsplit(r.url).query for r in fake.sent] == ["domain=north.example"]
    assert "  enrichment: 1 lookups not sent, 0 failed" in lines
