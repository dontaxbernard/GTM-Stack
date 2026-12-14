import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import inbound
from gtm_stack.cli import inbound_run
from gtm_stack.core.client import Monitor
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from tests.calendar_booking.test_calendar import ENV as CAL_ENV
from tests.calendar_booking.test_calendar import REFS as CAL_REFS
from tests.calendar_booking.test_calendar import TOKEN as CAL_TOKEN
from tests.cli.test_outbound_run import NOW, day, synced
from tests.connections.test_integrations import APOLLO_OK, ENV, REFS, Fake

FORM = "0a1b2c3d-1111-2222-3333-444455556666"
SUBMISSIONS = f"/form-integrations/v1/submissions/forms/{FORM}"
ANA = "/calendar/v3/users/me/calendarList/ana%40example.com"
RUN = "{}/inbound/hubspot/runs/20261206T120000000000Z"


def ms(days_ago: float) -> int:
    return int((NOW - timedelta(days=days_ago)).timestamp() * 1000)


def sign_up(cid: str, days_ago: float, email: str, message: str) -> dict[str, Any]:
    return {"conversionId": cid, "submittedAt": ms(days_ago),
            "values": [{"name": "email", "value": email}, {"name": "message", "value": message}]}  # fmt: skip


SIGN_UPS = [sign_up("c-4", 0.5, "rep@acme.test", "Can we see a demo next week?"),  # a known contact at acme
            sign_up("c-3", 1, "jo@newco.test", "What does pricing look like for 200 seats?"),  # a new company
            sign_up("c-2", 2, "it@acme.test", "I can't log in to my account"),  # support
            {"conversionId": None, "submittedAt": ms(3), "values": []}]  # fmt: skip
ROUTES: dict[str, Any] = {SUBMISSIONS: (200, {"results": SIGN_UPS}), **APOLLO_OK, **CAL_TOKEN,
                          ANA: (200, {"accessRole": "writer"}),
                          "/calendar/v3/freeBusy": (200, {"calendars": {"ana@example.com": {"busy": []}}})}  # fmt: skip


def setup(out: Path, *, calendar: bool = True) -> Fake:
    synced(out)
    conn = warehouse.connect(out / "warehouse.db")
    warehouse.migrate(conn)
    fake = Fake(ROUTES)
    for name, refs, settings in [("apollo", REFS["apollo"], {}),
                                 ("google_calendar", CAL_REFS, {"reps": "hubspot-owner-7=ana@example.com",
                                                       "timezone": "America/New_York", "hours": "9-17"})][
                                :2 if calendar else 1]:  # fmt: skip
        ig.connect(conn, "acme", name, refs, settings=settings)
        ok, detail = ig.test(conn, "acme", name, transport=fake, audit=guard.ListAudit(), monitor=Monitor(),
                             env=ENV | CAL_ENV, sleep=lambda s: None)  # fmt: skip
        assert ok, detail
        ig.enable(conn, "acme", name)
    conn.close()
    return fake


def run(out: Path, fake: Fake, *args: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = inbound_run.main(["--crm", "hubspot", "--out", str(out), "--tenant", "acme", *args],
                            env=ENV | CAL_ENV | {"HUBSPOT_TOKEN": "test-access-value"}, transport=fake,
                            say=lines.append, clock=lambda: NOW, timer=inbound.SimClock())  # fmt: skip
    return code, lines


def plan(out: Path) -> dict[str, Any]:
    return dict(json.loads((out / "inbound" / "hubspot" / "plan.json").read_text(encoding="utf-8")))


def test_real_sign_ups_are_routed_against_the_synced_crm_and_nothing_is_written(tmp_path: Path) -> None:
    fake = setup(tmp_path)
    code, lines = run(tmp_path, fake, "--form", FORM, "--paid-lookups")
    assert code == 0 and lines == [
        "inbound-run: hubspot: 4 sign-ups read, 2 routed to a rep",
        "  also: bad_shape 1, support 1",
        "  2 with a free slot found; 2 CRM assignments wait for a person's yes, and each calendar hold follows its "
        "assignment (nothing written)",
        f"inbound-run: plan and rep context written to {RUN.format(tmp_path)} (and "
        f"{tmp_path / 'inbound' / 'hubspot' / 'plan.json'})"]
    assert json.loads(Path(RUN.format(tmp_path), "plan.json").read_text(encoding="utf-8")) == plan(tmp_path)
    audit = json.loads(Path(RUN.format(tmp_path), "audit.json").read_text(encoding="utf-8"))
    assert {r["rule_id"] for r in audit if r["decision"] != "allow"} == {"GG6"}  # the refused assignments
    leads = {lead["submission_id"]: lead for lead in plan(tmp_path)["leads"]}
    acme, newco = leads["hubspot-form:c-4"], leads["hubspot-form:c-3"]
    assert (acme["account_id"], acme["route"], acme["owner_id"]) == ("hubspot:acme", "owner", "hubspot-owner-7")
    assert (newco["account_id"], newco["route"], newco["owner_id"]) == (None, "sdr", "hubspot-owner-7")
    assert acme["slot"] and newco["slot"] and acme["crm_status"] == "pending_approval"
    text = (tmp_path / "inbound" / "hubspot" / "plan.json").read_text(encoding="utf-8")
    assert "@" not in text and "demo next week" not in text
    packets = json.loads((tmp_path / "inbound" / "hubspot" / "packets.json").read_text(encoding="utf-8"))
    assert {p["submission_id"]: p["email"] for p in packets} == {"hubspot-form:c-4": "rep@acme.test",
                                                                 "hubspot-form:c-3": "jo@newco.test"}
    assert not any("@" in line for line in lines)
    # Only reads left the machine: the form API, the enrichment lookups and the calendar's free/busy.
    assert all(r.method == "GET" or r.url.endswith(("/token", "/freeBusy")) for r in fake.sent)
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    touches = warehouse.rows(conn, "touches")
    conn.close()
    assert [(t["contact_id"], t["channel"]) for t in touches] == [("hubspot:acme1", "inbound_form")]
    # A re-run skips what it has seen.
    code, lines = run(tmp_path, fake, "--form", FORM)
    assert code == 0 and lines[:2] == ["inbound-run: hubspot: 4 sign-ups read, 0 routed to a rep",
                                       "  also: bad_shape 1, redelivered 3"]
    assert (tmp_path / "inbound" / "hubspot" / "runs").is_dir()


def test_with_no_calendar_reps_book_by_hand_and_a_csv_export_is_a_source(tmp_path: Path) -> None:
    fake = setup(tmp_path, calendar=False)
    export = tmp_path / "webflow.csv"
    export.write_text("Date,Email,Message,trap\n12/06/2026 04:00:00,jo@newco.test,Pricing please,\n"
                      "12/06/2026 04:01:00,kim@gmail.com,Can we see a demo?,\n"
                      "12/06/2026 04:02:00,bot@spam.test,Buy now,http://x.test\n", encoding="utf-8")  # fmt: skip
    before = len(fake.sent)
    code, lines = run(tmp_path, fake, "--csv", str(export), "--sdr", "hubspot:owner:9", "--time-column", "Date",
                      "--time-format", "%m/%d/%Y %H:%M:%S", "--time-zone", "America/New_York", "--email-column",
                      "Email", "--message-column", "Message", "--honeypot-column", "trap")  # fmt: skip
    assert code == 0 and lines[:2] == ["inbound-run: hubspot: 3 sign-ups read, 2 routed to a rep", "  also: spam 1"]
    assert "  no calendar is connected, so reps book by hand (see docs/calendar.md)" in lines
    leads = plan(tmp_path)["leads"]
    assert {lead["owner_id"] for lead in leads} == {"hubspot-owner-9"} and not any(lead["slot"] for lead in leads)
    assert all(lead["submission_id"].startswith("webflow:") for lead in leads)
    assert fake.sent[before:] == []  # cached answers only: no paid lookup, and no calendar to ask
    # Nothing cached reads as "not found", never as an outage: no dead letters, no fallbacks.
    assert not (tmp_path / "inbound" / "hubspot" / "dlq.json").exists()
    assert plan(tmp_path)["fallbacks"] == {"no slot found": 2}  # no calendar: the rep books by hand


def test_a_webmail_address_is_never_looked_up(tmp_path: Path) -> None:
    fake = setup(tmp_path, calendar=False)
    export = tmp_path / "form.csv"
    export.write_text("submitted_at,email,message\n2026-12-06T09:00:00Z,kim@gmail.com,Can we see a demo?\n",
                      encoding="utf-8")  # fmt: skip
    before = len(fake.sent)
    assert run(tmp_path, fake, "--csv", str(export), "--paid-lookups")[0] == 0
    assert fake.sent[before:] == [] and plan(tmp_path)["counts"]["routed"] == 1


def no_owners(out: Path) -> None:
    synced(out)
    conn = warehouse.connect(out / "crm" / "hubspot" / "warehouse.db")
    with conn:
        conn.execute("UPDATE accounts SET owner_id = NULL")
    conn.close()


@pytest.mark.parametrize(("prepare", "args", "message"), [
    (lambda out: None, ["--form", FORM], "no hubspot sync yet"),
    (synced, [], "name a source: --form <HubSpot form id> (repeat for each form), or --csv <export file>"),
    (synced, ["--form", "contact-us"], "not a HubSpot form id: 'contact-us'"),
    (synced, ["--csv", "gone.csv"], "gone.csv can't be read"),
    (synced, ["--csv", "gone.csv", "--time-zone", "Mars/Base"], "unknown time zone 'Mars/Base'"),
    (no_owners, ["--form", FORM], "no reps: the CRM's accounts have no owners, so name who takes sign-ups with --sdr"),
])  # fmt: skip
def test_the_run_is_refused_with_what_to_do(tmp_path: Path, prepare: Any, args: list[str], message: str) -> None:
    prepare(tmp_path)
    code, lines = run(tmp_path, Fake(ROUTES), *args)
    assert code == 1 and len(lines) == 1 and lines[0].startswith("inbound-run: refused: ")
    assert message in lines[0] and not (tmp_path / "inbound" / "hubspot" / "plan.json").exists()


def test_a_run_waits_for_a_sync_in_progress(tmp_path: Path) -> None:
    fake = setup(tmp_path)
    with sync.lock(tmp_path / "crm" / "hubspot" / "sync.lock"):
        code, lines = run(tmp_path, fake, "--form", FORM)
    assert code == 1 and lines == ["inbound-run: refused: another run is using this warehouse (lock sync.lock)"]


def test_the_real_clock_counts_seconds_per_lead_and_really_waits() -> None:
    now: list[float] = [100.0]
    waited: list[float] = []
    clock = inbound_run.RealClock(now=lambda: now[0], wait=waited.append)
    now[0] = 102.5
    assert clock.t == 2.5
    clock.t = 0.0
    now[0] = 103.0
    clock.sleep(1.5)
    assert clock.t == 0.5 and waited == [1.5]


def test_owner_ids_become_calendar_rep_names() -> None:
    assert inbound_run.rep_id("hubspot:owner:77") == "hubspot-owner-77"
    assert inbound_run.rep_id("salesforce:owner:005Ab") != inbound_run.rep_id("salesforce:owner:005aB")
    assert inbound_run.rep_id("salesforce:owner:005Ab").startswith("salesforce-owner-005ab-")
    assert inbound.sdr_for("0" * 64, sdrs=()) is None
    assert day(0) == "2026-12-06T12:00:00Z"


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5])
def test_export_retry_preserves_assignments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: int) -> None:
    from gtm_stack.data import briefs

    fake = setup(tmp_path)
    briefs.bind(tmp_path, "acme")
    write = briefs.write
    calls = 0

    def fail(path: Path, value: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise OSError("disk full")
        write(path, value)

    monkeypatch.setattr(briefs, "write", fail)
    args = ("--form", FORM, "--paid-lookups")
    assert run(tmp_path, fake, *args)[0] == 1
    conn = warehouse.connect(tmp_path / "crm/hubspot/warehouse.db")
    pending = warehouse.rows(conn, "pending_briefs")[0]
    assert "rep@acme.test" not in pending["payload"]
    before = warehouse.rows(conn, "inbound_leads")
    if fail_at == 1:
        empty = tmp_path / "empty.csv"
        empty.write_text("submitted_at,email,message\n")
        assert "original submissions" in run(tmp_path, fake, "--csv", str(empty))[1][0]
        with conn:
            conn.execute("UPDATE pending_briefs SET tenant='wrong'")
        assert "another business" in run(tmp_path, fake, *args)[1][0]
        with conn:
            conn.execute("UPDATE pending_briefs SET tenant='acme'")
    assert run(tmp_path, fake, *args)[0] == 0
    assert warehouse.rows(conn, "inbound_leads") == before
    assert not warehouse.rows(conn, "pending_briefs")
    assert plan(tmp_path)["leads"] == json.loads(pending["payload"])["plan"]["leads"]
    assert len(json.loads((tmp_path / "inbound/hubspot/packets.json").read_text())) == 2
    conn.close()


def test_erasure_cancels_pending_export_and_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from gtm_stack.cli import data_ops
    from gtm_stack.data import briefs

    fake = setup(tmp_path)
    original = briefs.publish

    def interrupt(*args: Any) -> None:
        raise OSError("interrupted")

    monkeypatch.setattr(briefs, "publish", interrupt)
    assert run(tmp_path, fake, "--form", FORM, "--paid-lookups")[0] == 1
    assert data_ops.run(["--out", str(tmp_path), "erase", "--tenant", "acme"], ask=lambda _: "Rep@Acme.Test ") == 0
    monkeypatch.setattr(briefs, "publish", original)
    assert run(tmp_path, fake, "--form", FORM)[0] == 0
    assert len(plan(tmp_path)["leads"]) == 1
    assert run(tmp_path, fake, "--form", FORM)[0] == 0
    for path in (tmp_path / "inbound").rglob("packets.json"):
        assert "rep@acme.test" not in path.read_text()


def test_partial_sync_stops_both_planners(tmp_path: Path) -> None:
    from tests.cli import test_outbound_run as outbound

    fake = setup(tmp_path)
    folder = tmp_path / "crm/hubspot"
    conn = warehouse.connect(folder / "warehouse.db")
    with conn:
        conn.execute("INSERT INTO crm_sync_runs (run_id, crm, mode, started_at, status) "
                     "VALUES ('partial','hubspot','incremental','2026-12-06T12:00:00Z','running')")
    conn.close()
    assert "incomplete" in run(tmp_path, fake, "--form", FORM)[1][0]
    assert "incomplete" in outbound.run(tmp_path, fake)[1][0]
    with sync.lock(folder / "sync.lock"):
        assert "another run" in outbound.run(tmp_path, fake)[1][0]
