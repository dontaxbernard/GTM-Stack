import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import copilot
import demo
import dq_checks as dq
import gtm_guard as guard
import inbound
import outbound
import pytest
import sample_data
import warehouse
from gtm_guard.client import Monitor, Request, Response

AT = "2026-11-27T10:00:00Z"  # a Friday, inside working hours


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    for name, rows in sample_data.generate(200).tables.items():
        warehouse.load(c, name, rows)
    yield c
    c.close()


class Run:
    def __init__(self, conn: sqlite3.Connection, tmp_path: Path, outages: inbound.Outages | None = None, *,
                 approve: Callable[[guard.Action], bool] | None = None, budget: float | None = inbound.BUDGET_S,
                 corpus: copilot.Corpus | None = None) -> None:  # fmt: skip
        self.conn, self.clock, self.audit, self.monitor = conn, inbound.SimClock(), guard.ListAudit(), Monitor()
        self.crm, self.dlq, self.budget = inbound.MockCRM(), guard.DeadLetterQueue(tmp_path / "dlq.json"), budget
        self.clients = inbound.inbound_clients(self.clock, outages or inbound.Outages(), audit=self.audit, monitor=self.monitor,
                                               crm=self.crm, approve=approve)  # fmt: skip
        tables = {t: warehouse.rows(conn, t) for t in copilot.TABLES}
        self.corpus = corpus or copilot.build_corpus(tables, [], now=sample_data.AS_OF)
        self.model = copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED))

    def __call__(self, subs: Sequence[Mapping[str, Any]]) -> inbound.Result:
        return inbound.process(self.conn, subs, clients=self.clients, clock=self.clock, corpus=self.corpus,
                               model=self.model, dlq=self.dlq, monitor=self.monitor, budget=self.budget)  # fmt: skip

    def row(self, sid: str) -> dict[str, Any]:
        return dict(self.conn.execute("SELECT * FROM inbound_leads WHERE submission_id = ?", (sid,)).fetchone())


def sub(sid: str = "s1", email: str = "buyer@newco-0001.test", message: str = "Can we get a demo?", **kw: Any
        ) -> dict[str, Any]:  # fmt: skip
    return {"submission_id": sid, "channel": "form", "received_at": AT, "email": email, "message": message,
            "website": ""} | kw  # fmt: skip


def account(conn: sqlite3.Connection, *, owned: bool = True) -> dict[str, Any]:
    deals = {o["account_id"] for o in warehouse.rows(conn, "opportunities") if o["outcome"] != "lost"}
    return next(a for a in warehouse.rows(conn, "accounts") if bool(a["owner_id"]) is owned
                and not a["account_id"].startswith("acc-d") and (not owned or a["account_id"] not in deals))  # fmt: skip


def qualifying_new_domain() -> str:
    look = outbound.MockEnrichment()
    return next(d for d in (f"newco-{i:04d}.test" for i in range(200)) if inbound.score(
        "demo", look.company(guard.Action("e", "o", "GET", "x"), d), None) >= inbound.QUALIFY_AT)  # fmt: skip


# --- the rules ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("message", "kind"), [("Can we see a DEMO?", "demo"), ("pricing for 50 seats", "pricing"),
                                               ("I can't log in, demo broken", "support"), ("hello", "general")])
def test_topic_reads_the_message(message: str, kind: str) -> None:
    assert inbound.topic(message) == kind


def test_score_uses_enrichment_and_falls_back_to_warehouse_headcount() -> None:
    assert inbound.score("demo", {"headcount": 200, "funding_stage": "series_a"}, None) == 85
    assert inbound.score("demo", {"headcount": 5000, "funding_stage": "seed"}, 200) == 45  # enrichment wins
    assert inbound.score("pricing", None, 200) == 60
    assert inbound.score("pricing", inbound.UNAVAILABLE, 200) == 60
    assert inbound.score("support", None, None) == 0


def test_the_same_person_always_gets_the_same_sdr_and_skip_moves_on() -> None:
    h = sample_data.email_hash("a@b.test")
    first = inbound.sdr_for(h)
    assert first == inbound.sdr_for(h) and first in inbound.SDRS
    assert inbound.sdr_for(h, [first]) not in (first, None)
    assert inbound.sdr_for(h, inbound.SDRS) is None
    assert len({inbound.sdr_for(sample_data.email_hash(f"p{i}@b.test")) for i in range(40)}) == len(inbound.SDRS)


def test_percentile_is_nearest_rank() -> None:
    assert inbound.percentile([], 0.95) == 0.0
    assert inbound.percentile([3.0, 1.0, 2.0], 0.5) == 2.0
    assert inbound.percentile([float(i) for i in range(1, 21)], 0.95) == 19.0


def test_worst_case_counts_every_timeout_and_wait() -> None:
    clients = inbound.inbound_clients(inbound.SimClock(), inbound.Outages(), audit=guard.ListAudit(),
                                      monitor=Monitor(), crm=inbound.MockCRM())  # fmt: skip
    assert inbound.worst_case(clients["enrichment"]) == 5.0  # 2 x 2 s + 1 s


def test_likely_objections_per_segment_with_a_warehouse_wide_fallback() -> None:
    tables: dict[str, list[dict[str, Any]]] = {"accounts": [{"account_id": "a", "segment_id": "s1"}, {"account_id": "b", "segment_id": "s2"}],
              "opportunities": [{"account_id": "a", "loss_reason": "timing"}, {"account_id": "a", "loss_reason": "price"},
                                {"account_id": "b", "loss_reason": "price"}, {"account_id": "gone", "loss_reason": "x"},
                                {"account_id": "a", "loss_reason": None}]}  # fmt: skip
    assert inbound.likely_objections(tables) == {"*": "price", "s1": "price", "s2": "price", "None": "x"}
    assert inbound.likely_objections({"accounts": [], "opportunities": []}) == {}


def test_calendar_offers_free_working_hour_slots_and_takes_holds() -> None:
    clock = inbound.SimClock()
    cal = inbound.MockCalendar(clock, inbound.Outages(calendars_down=frozenset({"down"})))
    url = "https://calendar.test/v1/calendars/sdr-01/free?from=2026-11-27T16:10:00%2B00:00&to=2026-11-30T12:00:00Z"
    free = json.loads(cal.send(Request("GET", url, {}), 2.0).body)
    days = {datetime.fromisoformat(s).weekday() for s in free}
    assert free and all(9 <= datetime.fromisoformat(s).hour < 17 for s in free) and days == {4, 0}
    assert min(free) >= "2026-11-27T16:30:00Z"
    assert cal.send(Request("POST", "https://calendar.test/v1/calendars/sdr-01/holds", {}), 2.0).status == 201
    assert cal.send(Request("GET", url.replace("sdr-01", "down"), {}), 2.0).status == 503
    assert clock.t == pytest.approx(0.45)


# --- one submission at a time ---------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", [
    "not a mapping", {"submission_id": "x"}, sub(extra="field"), sub(channel="fax"), sub(received_at="yesterday"),
    sub(received_at="2026-11-27T10:00:00"), sub(website=True), sub(submission_id=7),
])  # fmt: skip
def test_malformed_submissions_go_to_the_queue_and_are_never_stored(conn: sqlite3.Connection, tmp_path: Path,
                                                                    bad: Any) -> None:  # fmt: skip
    run = Run(conn, tmp_path)
    result = run([bad, sub()])
    assert result.counts["bad_shape"] == 1 and result.counts["routed"] == 1
    assert [v["reason"] for v in run.dlq.list().values()] == ["bad submission shape"]
    assert len(warehouse.rows(conn, "inbound_leads")) == 1
    assert run.monitor.report(1)["alerts"] == ["R1 dlq_not_empty", "R4 seam_failed"]


def test_an_empty_batch_fails_the_intake_seam(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    assert run([]).counts["submissions"] == 0
    assert run.monitor.report(0)["alerts"] == ["R4 seam_failed"]


def test_bots_and_bad_addresses_are_stored_without_any_address(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    result = run([sub("bot", website="http://x.test"), sub("bad", email="no-at-sign"), sub("ok")])
    assert (result.counts["spam"], result.counts["invalid_email"], result.counts["routed"]) == (1, 1, 1)
    assert run.row("bot")["outcome"] == "spam" and run.row("bad")["outcome"] == "invalid_email"
    assert run.row("bad")["email_hash"] is None
    assert run.row("ok")["email_hash"] == sample_data.email_hash("buyer@newco-0001.test")
    dump = "\n".join(conn.iterdump())
    assert "buyer@" not in dump and "no-at-sign" not in dump  # only hashes and domains are kept


def test_a_redelivery_and_a_rerun_change_nothing(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    first = run([sub(), sub()])
    assert (first.counts["routed"], first.counts["redelivered"]) == (1, 1)
    rows = warehouse.rows(conn, "inbound_leads")
    again = run([sub()])
    assert again.counts["redelivered"] == 1 and not again.leads and warehouse.rows(conn, "inbound_leads") == rows


def test_a_repeat_within_a_day_is_a_duplicate_and_after_a_day_is_new(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    later = (datetime.fromisoformat(AT) + timedelta(hours=23)).isoformat()
    much_later = (datetime.fromisoformat(AT) + timedelta(hours=49)).isoformat()
    result = run([sub("a"), sub("b", channel="email", email="BUYER@NewCo-0001.test", received_at=later),
                  sub("c", received_at=much_later)])  # fmt: skip
    assert result.counts["duplicate"] == 1 and result.counts["routed"] == 2
    assert run.row("b")["duplicate_of"] == "a" and run.row("b")["received_at"] == "2026-11-28T09:00:00Z"


def test_support_requests_get_no_rep(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    result = run([sub(message="I can't log in")])
    assert result.counts["support"] == 1 and not result.leads and run.row("s1")["owner_id"] is None


def test_a_known_account_goes_to_its_rep_with_a_full_packet(conn: sqlite3.Connection, tmp_path: Path) -> None:
    acc = account(conn)
    run = Run(conn, tmp_path)
    [lead] = run([sub(email=f"new.person@{acc['domain']}", message="pricing please")]).leads
    assert (lead.route, lead.owner_id, lead.account_id) == ("owner", acc["owner_id"], acc["account_id"])
    assert lead.slot is not None and lead.slot >= "2026-11-27T10:15:00Z" and not lead.fallbacks
    assert lead.context_s == pytest.approx(0.5) and lead.route_s == pytest.approx(0.35)
    for part in ("brief", "touchpoints", "objection"):
        assert lead.packet[part]["account_id"] == acc["account_id"]
    assert lead.packet["objection"]["likely"] in copilot.REASONS


def test_an_unowned_account_is_scored_and_sent_to_an_sdr(conn: sqlite3.Connection, tmp_path: Path) -> None:
    acc = account(conn, owned=False)
    with conn:
        conn.execute("DELETE FROM opportunities WHERE account_id = ?", (acc["account_id"],))
    run = Run(conn, tmp_path)
    company = outbound.MockEnrichment().company(guard.Action("e", "o", "GET", "x"), acc["domain"])
    result = run([sub("a", email=f"x@{acc['domain']}", message="hello")])
    points = inbound.score("general", company, acc["employees"])
    assert run.row("a")["score"] == points
    assert run.row("a")["outcome"] == ("routed" if points >= inbound.QUALIFY_AT else "nurture")
    result = run([sub("b", email=f"y@{acc['domain']}", received_at="2026-11-27T11:00:00Z")])
    [lead] = result.leads
    assert lead.route == "sdr" and lead.owner_id == inbound.sdr_for(sample_data.email_hash(f"y@{acc['domain']}"))


def test_a_new_company_gets_a_partial_packet(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    [lead] = run([sub(email=f"x@{qualifying_new_domain()}")]).leads
    assert lead.account_id is None and lead.route == "sdr" and lead.partial == ("new account: no warehouse history",)
    assert lead.packet["brief"] is None and lead.packet["objection"]["likely"] in copilot.REASONS
    assert lead.packet["company"]["headcount"] > 0


def test_a_new_company_not_found_is_scored_on_intent_alone(conn: sqlite3.Connection, tmp_path: Path) -> None:
    look = outbound.MockEnrichment()
    gone = next(d for d in (f"newco-{i:04d}.test" for i in range(500)) if look.company(
        guard.Action("e", "o", "GET", "x"), d) is None)  # fmt: skip
    run = Run(conn, tmp_path)
    result = run([sub(email=f"x@{gone}")])
    assert result.counts["nurture"] == 1 and run.row("s1")["score"] == 45 and not run.dlq.list()


def test_enrichment_timeout_still_routes_a_demo_request_inside_the_budget(conn: sqlite3.Connection,
                                                                         tmp_path: Path) -> None:  # fmt: skip
    run = Run(conn, tmp_path, inbound.Outages(timeouts=frozenset({"slow.test"})))
    result = run([sub("a", email="x@slow.test"), sub("b", email="y@slow.test", message="hello",
                                                     received_at="2026-11-27T11:00:00Z")])  # fmt: skip
    [lead] = result.leads
    assert lead.fallbacks == ("enrichment unavailable", "calendar skipped: over the latency budget")
    assert lead.context_s == pytest.approx(4.25) and lead.slot is None
    assert result.counts["nurture"] == 1  # a vague message with no enrichment is not worth a rep's call
    assert sorted(v["reason"] for v in run.dlq.list().values()) == ["enrichment unavailable"] * 2


def test_with_no_budget_the_same_timeout_makes_the_rep_wait(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, inbound.Outages(timeouts=frozenset({"slow.test"})), budget=None)
    [lead] = run([sub(email="x@slow.test")]).leads
    assert lead.fallbacks == ("enrichment unavailable",) and lead.slot is not None
    assert lead.context_s == pytest.approx(4.4)


def test_a_budget_too_small_for_any_call_skips_both(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, budget=1.0)
    [lead] = run([sub()]).leads
    assert lead.fallbacks == ("enrichment unavailable", "calendar skipped: over the latency budget")
    assert lead.context_s == 0.0 and not any(r["method"] == "GET" for r in run.audit.records)


@pytest.mark.parametrize("body", [b"{not json", b'{"headcount": "many", "funding_stage": "seed"}'])
def test_a_bad_enrichment_answer_is_unavailable(conn: sqlite3.Connection, tmp_path: Path, body: bytes) -> None:
    run = Run(conn, tmp_path)
    run.clients["enrichment"].transport = type("Bad", (), {"send": lambda self, r, t: Response(200, {}, body)})()
    [lead] = run([sub()]).leads
    assert lead.fallbacks[0] == "enrichment unavailable"


def test_a_down_sdr_calendar_moves_the_lead_to_the_next_sdr(conn: sqlite3.Connection, tmp_path: Path) -> None:
    email = f"x@{qualifying_new_domain()}"
    first = inbound.sdr_for(sample_data.email_hash(email))
    run = Run(conn, tmp_path, inbound.Outages(calendars_down=frozenset({str(first)})))
    [lead] = run([sub(email=email)]).leads
    assert lead.owner_id == inbound.sdr_for(sample_data.email_hash(email), [str(first)]) and lead.slot
    assert lead.fallbacks[0].startswith(f"no slot from {first}: moved to")


def test_all_calendars_down_leaves_the_booking_to_the_rep(conn: sqlite3.Connection, tmp_path: Path) -> None:
    acc = account(conn)
    run = Run(conn, tmp_path, inbound.Outages(calendars_down=frozenset((*inbound.SDRS, acc["owner_id"]))))
    owner, sdr = run([sub("a", email=f"x@{acc['domain']}"), sub("b", email=f"x@{qualifying_new_domain()}")]).leads
    assert owner.fallbacks == ("no slot found: the rep books by hand",) and owner.slot is None
    assert sdr.fallbacks[-1] == "calendar skipped: over the latency budget" and len(sdr.fallbacks) == 3
    assert sdr.context_s <= inbound.BUDGET_S


def test_with_no_budget_every_sdr_calendar_is_tried(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, inbound.Outages(calendars_down=frozenset(inbound.SDRS)), budget=None)
    [lead] = run([sub(email=f"x@{qualifying_new_domain()}")]).leads
    assert lead.fallbacks[-1] == "no slot found: the rep books by hand" and len(lead.fallbacks) == len(inbound.SDRS)


@pytest.mark.parametrize("body", [b"{not json", b'{"slots": 1}', b"[1]", b"[]"])
def test_a_bad_or_empty_calendar_answer_gives_no_slot(conn: sqlite3.Connection, tmp_path: Path, body: bytes) -> None:
    acc = account(conn)
    run = Run(conn, tmp_path)
    run.clients["calendar"].transport = type("Bad", (), {"send": lambda self, r, t: Response(200, {}, body)})()
    [lead] = run([sub(email=f"x@{acc['domain']}")]).leads
    assert lead.slot is None and lead.fallbacks == ("no slot found: the rep books by hand",)


def test_without_a_persons_yes_no_write_reaches_the_crm_or_calendar(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    result = run([sub()])
    assert result.writes == {"written": 0, "refused": 2, "failed": 0} and not run.crm.received
    writes = [r for r in run.audit.records if r["method"] == "POST"]
    assert [(r["operation"], r["decision"], r["rule_id"]) for r in writes] == [
        ("assign_lead", "deny", "GG6"), ("hold_slot", "deny", "GG6")]  # fmt: skip


def test_approved_writes_carry_the_same_idempotency_key_on_every_run(tmp_path: Path) -> None:
    keys = []
    for n in range(2):
        c = warehouse.connect(":memory:")
        warehouse.migrate(c)
        for name, rows in sample_data.generate(200).tables.items():
            warehouse.load(c, name, rows)
        run = Run(c, tmp_path / str(n), approve=lambda a: True)
        assert run([sub()]).writes == {"written": 2, "refused": 0, "failed": 0}
        [req] = run.crm.received
        assert json.loads(req.body or b"") == {"owner_id": run.row("s1")["owner_id"], "route": "sdr",
                                               "submission_id": "s1"}  # fmt: skip
        keys.append(req.headers["Idempotency-Key"])
        c.close()
    assert keys[0] == keys[1]


def test_an_approved_write_that_fails_waits_in_the_queue(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, approve=lambda a: True)
    run.clients["crm"].transport = type("Down", (), {"send": lambda self, r, t: Response(503, {}, b"")})()
    result = run([sub()])
    assert result.writes == {"written": 1, "refused": 0, "failed": 1} and result.counts["routed"] == 1
    assert [v["reason"] for v in run.dlq.list().values()] == ["assign_lead failed"]


def test_a_known_contact_becomes_a_touch_so_build_2_skips_them(conn: sqlite3.Connection, tmp_path: Path) -> None:
    tables = demo._tables(conn)
    [cid] = demo._picked(tables)[:1]
    contact = next(c for c in tables["contacts"] if c["contact_id"] == cid)
    domain = next(a["domain"] for a in tables["accounts"] if a["account_id"] == contact["account_id"])
    mine = [s for s in inbound.sample(tables, known=[cid]).submissions
            if s.get("email") == inbound.address_of(contact, domain)]  # fmt: skip
    run = Run(conn, tmp_path)
    run(mine)
    [touch] = [t for t in warehouse.rows(conn, "touches") if t["touch_id"].startswith("inb-")]
    assert touch["contact_id"] == cid and touch["channel"] == "inbound_form"
    assert cid not in demo._picked(demo._tables(conn))


def test_a_failed_corpus_makes_the_packet_partial_not_invented(conn: sqlite3.Connection, tmp_path: Path) -> None:
    acc = account(conn)
    tables = {t: warehouse.rows(conn, t) for t in copilot.TABLES}
    good = copilot.build_corpus(tables, [], now=sample_data.AS_OF)
    bad = copilot.Corpus(good.docs, good.accounts, good.dropped, dq.run_suite("x", [
        dq.row_count([], min=1)]))  # fmt: skip
    run = Run(conn, tmp_path, corpus=bad)
    [lead] = run([sub(email=f"x@{acc['domain']}")]).leads
    assert lead.partial == ("copilot refused: brief", "copilot refused: touchpoints", "copilot refused: objection")
    assert all(lead.packet[k]["citations"] == [] for k in ("brief", "touchpoints", "objection"))


def test_report_holds_counts_latency_and_no_packets(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, inbound.Outages(timeouts=frozenset({"slow.test"})))
    result = run([sub("a"), sub("b", email="x@slow.test", received_at="2026-11-27T11:00:00Z")])
    rep = inbound.report(result, run.monitor, len(run.dlq.list()))
    assert rep["applied"] is False and rep["latency_s"]["over_budget"] == 0
    assert rep["latency_s"]["context_max"] == pytest.approx(4.25)
    assert rep["fallbacks"] == {"enrichment unavailable": 1, "calendar skipped": 1}
    assert rep["partial"] == {"new account": 2} and all("packet" not in lead for lead in rep["leads"])
    assert "@" not in json.dumps(rep)


# --- the sample day -------------------------------------------------------------------------------------------


def test_clean_sample_has_no_plants() -> None:
    tables = sample_data.generate(200, plants=False).tables
    smp = inbound.sample(tables, plants=False)
    assert smp.outages == inbound.Outages() and smp.answer_key["redelivered"] == 0
    assert len({s["submission_id"] for s in smp.submissions}) == len(smp.submissions) == 20


def test_address_of_recovers_only_a_matching_address() -> None:
    tables = sample_data.generate(20).tables
    c = tables["contacts"][0]
    domain = next(a["domain"] for a in tables["accounts"] if a["account_id"] == c["account_id"])
    address = inbound.address_of(c, domain)
    assert address is not None and sample_data.email_hash(address) == c["email_hash"]
    assert inbound.address_of(c, "other.test") is None


def test_sample_skips_a_known_contact_it_cannot_recover_and_still_plants_a_calendar_outage() -> None:
    tables = sample_data.generate(20).tables
    tables["contacts"][0]["email_hash"] = "0" * 64
    tables["accounts"] = [a for a in tables["accounts"] if not a["account_id"].startswith("acc-d")][:3]
    smp = inbound.sample(tables, known=[tables["contacts"][0]["contact_id"]])
    assert smp.answer_key["known_contacts"] == [] and len(smp.answer_key["calendars_down"]) == 1
