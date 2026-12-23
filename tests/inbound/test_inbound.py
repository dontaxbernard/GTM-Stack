import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import copilot, enrichment, inbound, outbound, scoring
from gtm_stack import core as guard
from gtm_stack.core.client import Monitor, Request, Response
from gtm_stack.data import sample_data, warehouse
from gtm_stack.quality import checks as dq

AT = "2026-11-27T10:00:00Z"  # a Friday, inside working hours
NOW = datetime.fromisoformat(AT)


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
                               model=self.model, dlq=self.dlq, monitor=self.monitor, budget=self.budget,
                               allow_test_domains=True)  # fmt: skip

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


def tables_of(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    return {t: warehouse.rows(conn, t) for t in ("accounts", "contacts", "signals", "opportunities", "touches")}


def picked(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> list[str]:
    """The contacts Build 2 would email today."""
    enrich = guard.guarded(outbound.POLICY, audit=guard.ListAudit())(enrichment.MockEnrichment().company)
    return [lead.contact_id for lead in outbound.build_leads(tables, enrich, now=sample_data.AS_OF).leads]


def qualifying_new_domain() -> str:
    look = enrichment.MockEnrichment()
    return next(d for d in (f"newco-{i:04d}.test" for i in range(200)) if inbound.score(
        "demo", look.company(guard.Action("e", "o", "GET", "x"), d), None) >= inbound.QUALIFY_AT)  # fmt: skip


# --- the rules ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("message", "kind"), [("Can we see a DEMO?", "demo"), ("pricing for 50 seats", "pricing"),
                                               ("I can't log in, demo broken", "demo"), ("hello", "general")])
def test_topic_reads_the_message(message: str, kind: str) -> None:
    assert inbound.topic(message) == kind


@pytest.mark.parametrize(("message", "kind"), [
    ("Our data is an error-prone mess, we'd like a walkthrough", "demo"),  # sales intent outranks a support word
    ("Not interested in a demo, just want docs", "general"),  # a negated word does not count
    ("We don\u2019t need a quote", "general"),
    ("Need a proposal for procurement", "pricing"),
    ("Password reset email never arrives", "support"),
    ("Is the logins page down?", "general"),  # whole words only: "logins" is not "login"
    ("How do I replace a user?", "support"), ("Please cancel my contract", "support"),  # customers, not buyers
    ("Refund my purchase", "support"), ("How much is it?", "pricing"),
    ("We are not looking for a demo, login fails", "support"),
    ("We offer payroll and our prices are low", "general"),  # a pitch's own price is no question
    ("We offer payroll. What are your prices?", "pricing"), ("Can we buy 50 seats?", "pricing"),
    ("We can rank your site first, want a demo?", "general"), ("How do you rank your leads? Demo please", "demo"),
    ("Not interested in a demo or pricing, the export is broken", "support"),  # a negated list does not count
])  # fmt: skip
def test_topic_matches_whole_words_and_puts_sales_first(message: str, kind: str) -> None:
    assert inbound.topic(message) == kind


@pytest.mark.parametrize(("name", "size", "floor"), [
    ("topics.json", 117, 117),  # the set the phrases were written against: proves fit, not accuracy
    ("topics-heldout.json", 30, 26),  # never tuned on: 87%
    ("topics-heldout-v2.json", 80, 63),  # written independently of the classifier, never tuned on: 79%, under 85%
])  # fmt: skip
def test_topic_keeps_its_floor_on_the_labeled_messages(name: str, size: int, floor: int) -> None:
    labeled = json.loads((Path(__file__).parents[2] / "fixtures/inbound" / name).read_text(encoding="utf-8"))
    rows = labeled["messages"]
    got = [(r["topic"], inbound.topic(r["message"])) for r in rows]
    assert len(rows) == size and sum(want == have for want, have in got) >= floor
    sales = [have for want, have in got if want in ("demo", "pricing")]
    assert "support" not in sales  # no sales request is sent to support


def test_score_uses_enrichment_and_falls_back_to_warehouse_headcount() -> None:
    assert inbound.score("demo", {"headcount": 200, "funding_stage": "series_a"}, None) == 85
    assert inbound.score("demo", {"headcount": 5000, "funding_stage": "seed"}, 200) == 45  # enrichment wins
    assert inbound.score("pricing", None, 200) == 60  # not found: warehouse headcount
    assert inbound.score("pricing", inbound.UNAVAILABLE, 200) == 60  # unavailable: warehouse headcount
    assert inbound.score("general", None, None) == 15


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
    "not a mapping", None, 5, ["submission_id"], sub(submission_id="x@y.test"), sub(submission_id=""),
    sub(submission_id="a" * 129), {"submission_id": "x"}, sub(extra="field"), sub(channel="fax"), sub(received_at="yesterday"),
    sub(received_at="2026-11-27T10:00:00"), sub(website=True), sub(submission_id=7),
    sub(received_at="9999-12-31T20:00:00+00:00"), sub(received_at="0001-01-01T00:00:00+05:00"),
    sub(received_at="9999-12-31T23:59:59-05:00"), sub(received_at="1999-12-31T23:59:59+00:00"),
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
    assert lead.context_s == pytest.approx(0.35) and lead.route_s == pytest.approx(0.5)
    for part in ("brief", "touchpoints", "objection"):
        assert lead.packet[part]["account_id"] == acc["account_id"]
    assert lead.packet["objection"]["likely"] in copilot.REASONS
    assert run.row("s1")["slot"] == lead.slot and run.row("s1")["crm_status"] == "pending_approval"


def test_an_unowned_account_is_scored_and_sent_to_an_sdr(conn: sqlite3.Connection, tmp_path: Path) -> None:
    acc = account(conn, owned=False)
    with conn:
        conn.execute("DELETE FROM opportunities WHERE account_id = ?", (acc["account_id"],))
    run = Run(conn, tmp_path)
    company = enrichment.MockEnrichment().company(guard.Action("e", "o", "GET", "x"), acc["domain"])
    result = run([sub("a", email=f"x@{acc['domain']}", message="hello")])
    points = inbound.score("general", company, acc["employees"])
    head, stage = (company["headcount"], company["funding_stage"]) if company else (acc["employees"], None)
    assert run.row("a")["score"] == points == 15 + scoring.fit_timing(head, stage)
    result = run([sub("b", email=f"y@{acc['domain']}", received_at="2026-11-27T11:00:00Z")])
    [lead] = result.leads
    assert lead.route == "sdr" and lead.owner_id == inbound.sdr_for(sample_data.email_hash(f"y@{acc['domain']}"))


def test_a_new_company_gets_a_partial_packet(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    [lead] = run([sub(email=f"x@{qualifying_new_domain()}")]).leads
    assert lead.account_id is None and lead.route == "sdr" and lead.partial == ("new account: no warehouse history",)
    assert lead.packet["brief"] is None and lead.packet["objection"]["likely"] in copilot.REASONS
    assert lead.packet["company"]["headcount"] > 0


def test_a_new_company_not_found_is_still_routed_for_a_demo_but_nurtured_when_vague(conn: sqlite3.Connection,
                                                                                    tmp_path: Path) -> None:  # fmt: skip
    look = enrichment.MockEnrichment()
    gone = [d for d in (f"newco-{i:04d}.test" for i in range(500)) if look.company(
        guard.Action("e", "o", "GET", "x"), d) is None][:2]  # fmt: skip
    run = Run(conn, tmp_path)
    result = run([sub("a", email=f"x@{gone[0]}"), sub("b", email=f"x@{gone[1]}", message="hello")])
    assert run.row("a")["outcome"] == "routed" and run.row("a")["score"] == 45
    assert run.row("b")["outcome"] == "nurture" and not run.dlq.list() and len(result.leads) == 1


def test_enrichment_timeout_still_routes_a_demo_request_inside_the_budget(conn: sqlite3.Connection,
                                                                         tmp_path: Path) -> None:  # fmt: skip
    run = Run(conn, tmp_path, inbound.Outages(timeouts=frozenset({"slow.test"})))
    result = run([sub("a", email="x@slow.test"), sub("b", email="y@slow.test", message="hello",
                                                     received_at="2026-11-27T11:00:00Z")])  # fmt: skip
    [lead] = result.leads
    assert lead.fallbacks == ("enrichment unavailable",) and lead.slot is not None
    assert lead.context_s == pytest.approx(4.25) and lead.route_s == pytest.approx(4.4)  # one short calendar try
    assert result.counts["nurture"] == 1  # a vague message with no enrichment is not worth a rep's call
    assert sorted(v["reason"] for v in run.dlq.list().values()) == ["enrichment unavailable"] * 2


def test_batch_retry_settings_without_a_budget_make_the_rep_wait(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, inbound.Outages(timeouts=frozenset({"slow.test"})), budget=None)
    run.clients = inbound.inbound_clients(run.clock, inbound.Outages(timeouts=frozenset({"slow.test"})),
                                          audit=run.audit, monitor=run.monitor, crm=run.crm, attempts=4,
                                          timeout=10.0, backoff=guard.Backoff())  # fmt: skip
    [lead] = run([sub(email="x@slow.test")]).leads
    assert lead.fallbacks == ("enrichment unavailable",) and lead.route_s == pytest.approx(43.65)


def test_the_budget_cuts_tries_and_skips_a_call_with_no_time_left(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, budget=0.8)
    [lead] = run([sub()]).leads  # one 0.8 s lookup try (0.35 s used), then under 0.5 s left for the calendar
    assert lead.fallbacks == ("calendar skipped: no time left in the budget",) and lead.slot is None
    assert lead.route_s == pytest.approx(0.35)
    run = Run(conn, tmp_path, budget=0.3)
    [lead] = run([sub("s2", email="other@newco-0002.test")]).leads
    assert lead.fallbacks == ("enrichment unavailable", "calendar skipped: no time left in the budget")
    assert lead.route_s == 0.0 and not any(r["method"] == "GET" for r in run.audit.records)


def test_within_fits_the_tries_to_the_time_left() -> None:
    clients = inbound.inbound_clients(inbound.SimClock(), inbound.Outages(), audit=guard.ListAudit(),
                                      monitor=Monitor(), crm=inbound.MockCRM())  # fmt: skip
    c = clients["calendar"]
    assert inbound.within(c, None) is c
    full = inbound.within(c, 5.0)
    one = inbound.within(c, 2.5)
    short = inbound.within(c, 1.0)
    assert full is not None and (full.attempts, full.timeout) == (2, 2.0)
    assert one is not None and (one.attempts, one.timeout) == (1, 2.0)
    assert short is not None and (short.attempts, short.timeout) == (1, 1.0)
    assert inbound.within(c, 0.49) is None and inbound.within(c, -1.0) is None
    assert (c.attempts, c.timeout) == (2, 2.0)  # the shared client is never changed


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
    email = f"x@{qualifying_new_domain()}"
    run = Run(conn, tmp_path, inbound.Outages(calendars_down=frozenset((*inbound.SDRS, acc["owner_id"]))))
    owner, sdr = run([sub("a", email=f"x@{acc['domain']}"), sub("b", email=email)]).leads
    assert owner.fallbacks == ("no slot found: the rep books by hand",) and owner.slot is None
    assert sdr.fallbacks[-1] == "no slot found: the rep books by hand" and len(sdr.fallbacks) == len(inbound.SDRS)
    assert sdr.route_s == pytest.approx(1.75)  # later tries are cut to one each to stay inside the budget
    assert sdr.owner_id == inbound.sdr_for(sample_data.email_hash(email))  # stays with its own SDR
    approved = inbound.inbound_clients(run.clock, inbound.Outages(), audit=run.audit, monitor=run.monitor,
                                       crm=run.crm, approve=lambda a: True)  # fmt: skip
    assert inbound.retry_writes(conn, approved, run.dlq, now=NOW) == {"written": 2, "refused": 0, "failed": 0}
    assert run.row("a")["crm_status"] == run.row("b")["crm_status"] == "done"  # no slot: nothing to hold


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
    assert result.writes == {"written": 0, "refused": 1, "failed": 0} and not run.crm.received
    writes = [r for r in run.audit.records if r["method"] == "POST"]
    assert [(r["operation"], r["decision"], r["rule_id"]) for r in writes] == [("assign_lead", "deny", "GG6")]
    assert result.leads[0].crm_status == "pending_approval"  # no hold for a lead the CRM does not have
    assert inbound.retry_writes(conn, run.clients, run.dlq, now=NOW) == {"written": 0, "refused": 1, "failed": 0}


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


def test_a_failed_assignment_is_queued_with_its_body_and_retried_once_back(conn: sqlite3.Connection,
                                                                          tmp_path: Path) -> None:  # fmt: skip
    run = Run(conn, tmp_path, approve=lambda a: True)
    real = run.clients["crm"].transport
    run.clients["crm"].transport = type("Down", (), {"send": lambda self, r, t: Response(503, {}, b"")})()
    result = run([sub()])
    lead = result.leads[0]
    assert result.writes == {"written": 0, "refused": 0, "failed": 1} and lead.crm_status == "failed"
    [item] = run.dlq.list().values()
    assert item == {"item": {"kind": "assign_lead", "submission_id": "s1", "owner_id": lead.owner_id,
                             "route": "sdr"}, "reason": "assign_lead failed"}  # fmt: skip
    run.clients["crm"].transport = real
    assert inbound.retry_writes(conn, run.clients, run.dlq, now=NOW) == {"written": 2, "refused": 0, "failed": 0}
    assert run.row("s1")["crm_status"] == "done" and not run.dlq.list()  # the queued failure is cleared
    assert inbound.retry_writes(conn, run.clients, run.dlq, now=NOW) == {"written": 0, "refused": 0, "failed": 0}


def test_a_hold_is_only_sent_after_the_crm_has_the_lead(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, approve=lambda a: a.operation == "hold_slot")
    run([sub()])
    assert not [r for r in run.audit.records if r["operation"] == "hold_slot"]


def test_a_known_contact_becomes_a_touch_so_build_2_skips_them(conn: sqlite3.Connection, tmp_path: Path) -> None:
    tables = tables_of(conn)
    [cid] = picked(tables)[:1]
    contact = next(c for c in tables["contacts"] if c["contact_id"] == cid)
    domain = next(a["domain"] for a in tables["accounts"] if a["account_id"] == contact["account_id"])
    mine = [s for s in inbound.sample(tables, known=[cid]).submissions
            if s.get("email") == inbound.address_of(contact, domain)]  # fmt: skip
    run = Run(conn, tmp_path)
    run(mine)
    [touch] = [t for t in warehouse.rows(conn, "touches") if t["touch_id"].startswith("inb-")]
    assert touch["contact_id"] == cid and touch["channel"] == "inbound_form"
    assert cid not in picked(tables_of(conn))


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
    assert (rep["latency_s"]["context_max"], rep["latency_s"]["route_max"]) == (pytest.approx(4.25), pytest.approx(4.4))
    assert rep["fallbacks"] == {"enrichment unavailable": 1}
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


def test_a_repeat_after_a_nurtured_or_support_request_is_looked_at_again(conn: sqlite3.Connection,
                                                                        tmp_path: Path) -> None:  # fmt: skip
    gone = next(d for d in (f"newco-{i:04d}.test" for i in range(500)) if enrichment.MockEnrichment().company(
        guard.Action("e", "o", "GET", "x"), d) is None)  # fmt: skip
    run = Run(conn, tmp_path)
    result = run([sub("a", email=f"x@{gone}", message="hello"), sub("b", email=f"x@{gone}", received_at="2026-11-27T10:30:00Z"),
                  sub("c", email="y@y.test", message="login broken"), sub("d", email="y@y.test",
                                                                           received_at="2026-11-27T10:30:00Z")])
    assert [run.row(x)["outcome"] for x in "abcd"] == ["nurture", "routed", "support", "routed"]
    assert result.counts["duplicate"] == 0


def test_a_repeat_delivered_out_of_order_in_a_later_batch_is_a_duplicate(conn: sqlite3.Connection,
                                                                        tmp_path: Path) -> None:  # fmt: skip
    run = Run(conn, tmp_path)
    run([sub("late", received_at="2026-11-27T11:00:00Z")])
    result = run([sub("early", received_at="2026-11-27T10:30:00Z")])
    assert result.counts["duplicate"] == 1 and run.row("early")["duplicate_of"] == "late"


def test_a_shared_domain_goes_to_the_oldest_account_or_its_merge_target(conn: sqlite3.Connection,
                                                                       tmp_path: Path) -> None:  # fmt: skip
    acc = account(conn)
    other = next(a for a in warehouse.rows(conn, "accounts") if a["owner_id"] and a["account_id"] != acc["account_id"])
    with conn:
        conn.execute("INSERT INTO accounts (account_id, domain, name, owner_id, source_ids) VALUES "
                     "('acc-zzzz', ?, 'Copy', 'rep-99', '{}')", (acc["domain"],))  # fmt: skip
        conn.execute("UPDATE accounts SET domain = 'merged.test', merged_into = ? WHERE account_id = ?",
                     (other["account_id"], "acc-zzzz"))  # fmt: skip
    run = Run(conn, tmp_path)
    a, b = run([sub("a", email=f"x@{acc['domain']}"), sub("b", email="x@merged.test")]).leads
    assert a.account_id == acc["account_id"] and b.account_id == other["account_id"]


def test_an_address_matches_its_account_through_case_and_subdomains(conn: sqlite3.Connection,
                                                                     tmp_path: Path) -> None:  # fmt: skip
    acc = account(conn)
    with conn:
        conn.execute("UPDATE accounts SET domain = ? WHERE account_id = ?", (acc["domain"].upper() + ".",
                                                                               acc["account_id"]))  # fmt: skip
        conn.execute("INSERT INTO accounts (account_id, domain, name, owner_id, source_ids) VALUES "
                     "('acc-zzzz', 'gmail.com', 'Webmail', 'rep-99', '{}')")  # no base domain: never matched by it
    run = Run(conn, tmp_path)
    leads = run([sub("a", email=f"x@{acc['domain']}"), sub("b", email=f"y@eu.{acc['domain']}"),
                 sub("c", email=f"z@mail.{acc['domain']}"), sub("d", email="w@gmail.com")]).leads  # fmt: skip
    assert [lead.account_id for lead in leads[:3]] == [acc["account_id"]] * 3
    assert run.row("d")["account_id"] == "acc-zzzz"  # exact domain still matches


def test_an_international_address_matches_its_account_stored_in_xn_form(conn: sqlite3.Connection,
                                                                         tmp_path: Path) -> None:  # fmt: skip
    acc = account(conn)
    with conn:
        conn.execute("UPDATE accounts SET domain = 'xn--bcher-kva.example' WHERE account_id = ?", (acc["account_id"],))
    run = Run(conn, tmp_path)
    assert [lead.account_id for lead in run([sub("a", email="jo@Bücher.example")]).leads] == [acc["account_id"]]
    assert run.row("a")["domain"] == "xn--bcher-kva.example"
    with conn:  # a domain synced before the xn-- form was stored as written still matches
        conn.execute("UPDATE accounts SET domain = 'Bücher.example.' WHERE account_id = ?", (acc["account_id"],))
    assert [lead.account_id for lead in run([sub("b", email="al@bücher.example")]).leads] == [acc["account_id"]]
    with conn:  # IDNA 2008 on both sides: faß is not fass
        conn.execute("UPDATE accounts SET domain = 'faß.example' WHERE account_id = ?", (acc["account_id"],))
    assert [lead.account_id for lead in run([sub("c", email="al@FASS.example"), sub("d", email="bo@faß.example")]
                                            ).leads][-1:] == [acc["account_id"]]  # fmt: skip
    assert run.row("c")["account_id"] != acc["account_id"] and run.row("d")["domain"] == "xn--fa-hia.example"


def test_real_intake_counts_a_reserved_domain_as_an_invalid_email(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path)
    subs = [sub("t", email="buyer@newco-0001.test"), sub("i", email="x@acme.invalid"), sub("ok", email="jo@acme.example")]
    result = inbound.process(conn, subs, clients=run.clients, clock=run.clock, corpus=run.corpus, model=run.model,
                             dlq=run.dlq, monitor=run.monitor)  # fmt: skip
    assert result.counts["invalid_email"] == 2 and run.row("ok")["domain"] == "acme.example"
    assert run.row("t")["outcome"] == run.row("i")["outcome"] == "invalid_email" and run.row("t")["email_hash"] is None


def test_a_base_domain_two_accounts_share_matches_neither(conn: sqlite3.Connection, tmp_path: Path) -> None:
    acc = account(conn)
    with conn:
        conn.execute("INSERT INTO accounts (account_id, domain, name, owner_id, source_ids) VALUES "
                     "('acc-zzzz', ?, 'Other Co', 'rep-99', '{}')", ("us." + acc["domain"],))  # fmt: skip
    run = Run(conn, tmp_path)
    run([sub("a", email=f"x@eu.{acc['domain']}"), sub("b", email=f"x@us.{acc['domain']}")])
    assert run.row("a")["account_id"] is None  # ambiguous: no account rather than maybe the wrong one
    assert run.row("b")["account_id"] == "acc-zzzz"  # an exact domain still wins


def test_an_unlisted_country_suffix_never_joins_strangers(conn: sqlite3.Connection, tmp_path: Path) -> None:
    with conn:
        conn.execute("INSERT INTO accounts (account_id, domain, name, owner_id, source_ids) VALUES "
                     "('acc-zzzz', 'acme.com.pl', 'Acme', 'rep-99', '{}')")  # fmt: skip
    run = Run(conn, tmp_path)
    run([sub("a", email="x@other.com.pl"), sub("b", email="x@eu.acme.com.pl")])
    assert run.row("a")["account_id"] is None and run.row("b")["account_id"] == "acc-zzzz"


def test_an_open_deal_is_routed_whatever_the_score_and_lost_deals_are_not(conn: sqlite3.Connection,
                                                                         tmp_path: Path) -> None:  # fmt: skip
    acc = account(conn, owned=False)
    with conn:
        conn.execute("DELETE FROM opportunities WHERE account_id = ?", (acc["account_id"],))
        conn.execute("UPDATE accounts SET employees = 5000 WHERE account_id = ?", (acc["account_id"],))
    timeouts = inbound.Outages(timeouts=frozenset({acc["domain"]}))  # no fit points from enrichment either
    run = Run(conn, tmp_path, timeouts)
    run([sub("a", email=f"x@{acc['domain']}", message="hello")])
    assert run.row("a")["outcome"] == "nurture" and run.row("a")["score"] == 15
    with conn:
        conn.execute("INSERT INTO opportunities (opp_id, account_id, stage, amount, created_at) VALUES "
                     "('opp-new', ?, 'evaluation', 10000, '2026-11-01T00:00:00Z')", (acc["account_id"],))  # fmt: skip
    run = Run(conn, tmp_path, timeouts)
    run([sub("b", email=f"y@{acc['domain']}", message="hello")])
    assert run.row("b")["outcome"] == "routed" and run.row("b")["route"] == "sdr"


def test_no_slot_is_offered_twice_within_or_across_batches(conn: sqlite3.Connection, tmp_path: Path) -> None:
    acc = account(conn)
    run = Run(conn, tmp_path)
    first = run([sub(f"a{i}", email=f"p{i}@{acc['domain']}") for i in range(3)]).leads
    later = run([sub("b", email=f"q@{acc['domain']}")]).leads
    slots = [lead.slot for lead in (*first, *later)]
    assert None not in slots and len(set(slots)) == 4 and {lead.owner_id for lead in first} == {acc["owner_id"]}


def test_a_refused_hold_after_an_assignment_is_retried_on_its_own(conn: sqlite3.Connection, tmp_path: Path) -> None:
    run = Run(conn, tmp_path, approve=lambda a: a.operation == "assign_lead")
    [lead] = run([sub()]).leads
    assert lead.crm_status == "assigned" and run.row("s1")["slot"] == lead.slot
    run.clients = inbound.inbound_clients(run.clock, inbound.Outages(), audit=run.audit, monitor=run.monitor,
                                          crm=run.crm, approve=lambda a: True)  # fmt: skip
    assert inbound.retry_writes(conn, run.clients, run.dlq, now=NOW) == {"written": 1, "refused": 0, "failed": 0}
    assert run.row("s1")["crm_status"] == "done" and len(run.crm.received) == 1  # the CRM is not sent it again


def test_a_retry_replaces_a_slot_that_is_past_and_drops_one_with_no_free_time(conn: sqlite3.Connection,
                                                                             tmp_path: Path) -> None:  # fmt: skip
    run = Run(conn, tmp_path)
    [lead] = run([sub()]).leads
    assert lead.slot is not None
    later = datetime.fromisoformat(lead.slot) + timedelta(days=1)
    run.clients = inbound.inbound_clients(run.clock, inbound.Outages(), audit=run.audit, monitor=run.monitor,
                                          crm=run.crm, approve=lambda a: True)  # fmt: skip
    inbound.retry_writes(conn, run.clients, run.dlq, now=later)
    fresh = run.row("s1")["slot"]
    assert fresh is not None and fresh >= (later + inbound.MIN_LEAD).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert run.row("s1")["crm_status"] == "done"
    run2 = Run(conn, tmp_path, inbound.Outages(calendars_down=frozenset(inbound.SDRS)))
    assert run2([sub("s2", email=f"z@{qualifying_new_domain()}")]).leads[0].slot is None
    with conn:
        conn.execute("UPDATE inbound_leads SET slot = ? WHERE submission_id = 's2'", (lead.slot,))
    inbound.retry_writes(conn, inbound.inbound_clients(run2.clock, inbound.Outages(calendars_down=frozenset(
        inbound.SDRS)), audit=run2.audit, monitor=run2.monitor, crm=run2.crm, approve=lambda a: True), run2.dlq, now=NOW)
    assert run.row("s2")["slot"] is None and run.row("s2")["crm_status"] == "done"  # the rep books by hand


def test_a_sign_up_that_fails_unexpectedly_is_queued_not_marked_handled_and_the_batch_goes_on(
        conn: sqlite3.Connection, tmp_path: Path) -> None:  # fmt: skip
    run = Run(conn, tmp_path)
    kept: list[str] = []

    def keep(lead: inbound.Lead) -> None:
        if lead.submission_id == "s2":
            raise OSError("disk full")
        kept.append(lead.submission_id)

    subs = [sub("s1"), sub("s2", email="two@newco-0001.test"), sub("s3", email="three@newco-0001.test")]
    result = inbound.process(conn, subs, clients=run.clients, clock=run.clock, corpus=run.corpus, model=run.model,
                             dlq=run.dlq, monitor=run.monitor, on_lead=keep, allow_test_domains=True)  # fmt: skip
    assert (result.counts["routed"], result.counts["failed"]) == (2, 1)
    assert result.writes == {"written": 0, "refused": 2, "failed": 0}  # nothing was asked for the failed one
    assert kept == [lead.submission_id for lead in result.leads] == ["s1", "s3"]
    assert [(v["item"], v["reason"]) for v in run.dlq.list().values()] == [
        ({"kind": "inbound", "submission_id": "s2"}, "unexpected OSError")]
    assert {r["submission_id"] for r in warehouse.rows(conn, "inbound_leads")} == {"s1", "s3"}
    # The next run picks it up: it was never marked handled.
    again = run(subs)
    assert (again.counts["redelivered"], again.counts["routed"]) == (2, 1) and again.leads[0].submission_id == "s2"
    assert again.writes["refused"] == 1  # asked once, by the run that handled it


def test_a_lead_saved_before_its_writes_is_finished_by_retry_not_routed_again(
        conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    run = Run(conn, tmp_path, approve=lambda action: True)

    def stop(*args: Any, **kw: Any) -> str:
        raise RuntimeError("the machine went down")

    with monkeypatch.context() as m:
        m.setattr(inbound, "_assign", stop)
        first = run([sub("s1")])
    assert (first.counts["routed"], first.counts["failed"]) == (1, 1) and first.leads == ()
    assert run.row("s1")["crm_status"] == "queued" and run.crm.received == []
    again = run([sub("s1")])
    assert again.counts["redelivered"] == 1 and run.crm.received == []  # not routed a second time
    assert inbound.retry_writes(conn, run.clients, run.dlq, now=sample_data.AS_OF)["written"] >= 1
    assert run.row("s1")["crm_status"] == "done" and len(run.crm.received) == 1
