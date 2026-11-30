import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import core as guard
from gtm_stack import reliability as r
from gtm_stack.core import webhooks
from gtm_stack.core.client import CallFailed, Client, Monitor, Request, Response
from gtm_stack.data import sample_data, warehouse

NOW = sample_data.AS_OF


@pytest.fixture(scope="module")
def planted() -> sample_data.Dataset:
    return sample_data.generate(200)


@pytest.fixture
def conn(planted: sample_data.Dataset) -> Iterator[sqlite3.Connection]:
    db = warehouse.connect(":memory:")
    warehouse.migrate(db)
    for name in sample_data.TABLES:
        warehouse.load(db, name, planted.tables[name])
    yield db
    db.close()


def tables(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    return {t: warehouse.rows(conn, t) for t in ("accounts", "contacts", "touches", "billing")}


def go(conn: sqlite3.Connection, plan: r.Plan, dlq: guard.DeadLetterQueue, monitor: Monitor) -> Any:
    return r.run(conn, plan, billing=r.MockBilling(plan), email=r.MockEmail(plan), dlq=dlq, monitor=monitor,
                 audit=guard.ListAudit(), sleep=lambda s: None)  # fmt: skip


def test_the_planted_run_matches_the_answer_key(conn: sqlite3.Connection, tmp_path: Path) -> None:
    plan = r.plan(tables(conn))
    key = plan.answer_key
    assert (plan.page_size, plan.pages, len(plan.billing_rows)) == (5, 9, 42)
    dlq, monitor = guard.DeadLetterQueue(tmp_path / "dlq.json"), Monitor()
    out = go(conn, plan, dlq, monitor)
    assert out == {"inserted": key["billing_rows"], "touch": key["touches"], "duplicate": 6, "recorded": 1,
                   "forged": 3, "refused": 4}  # fmt: skip
    reasons = sorted(v["reason"] for v in dlq.list().values())
    assert reasons == ["bad event shape", "bad row shape", "malformed json", "unknown account", "unknown campaign",
                       "unknown contact"]  # fmt: skip
    assert monitor.alerts(len(reasons)) == ["R1 dlq_not_empty", "R2 calls_failed", "R3 retry_rate", "R4 seam_failed",
                                            "R5 webhooks_forged"]  # fmt: skip
    assert key["before_lost"] == 20 and key["dlq"] == 6
    dumped = json.dumps(dlq.list())
    assert "email_hash" not in dumped and "evt-forged" not in dumped  # no raw bodies, nothing from forged ones


def test_the_clean_run_fires_no_alert(tmp_path: Path) -> None:
    db = warehouse.connect(":memory:")
    warehouse.migrate(db)
    for name, rows in sample_data.generate(200, plants=False).tables.items():
        warehouse.load(db, name, rows)
    plan = r.plan(tables(db), plants=False)
    dlq, monitor = guard.DeadLetterQueue(tmp_path / "dlq.json"), Monitor()
    out = go(db, plan, dlq, monitor)
    assert out["inserted"] == 0 and out["touch"] == 60 and dlq.list() == {} and monitor.alerts(0) == []
    assert plan.answer_key["dlq"] == 0 and plan.billing_failures == {} and plan.email_failures == ()
    db.close()


def test_sent_to_adds_one_event_per_contact(conn: sqlite3.Connection) -> None:
    plan = r.plan(tables(conn), plants=False, sent_to=["con-00001-0"])
    body = json.loads(plan.deliveries[-1][1])
    assert body["event_id"] == "evt-lead-con-00001-0" and body["arm_id"] is None and plan.answer_key["touches"] == 61


def client(transport: Any, monitor: Monitor | None = None) -> Client:
    return Client("billing", r.BILLING_BASE, r.POLICY, transport=transport, audit=guard.ListAudit(),
                  monitor=monitor or Monitor(), sleep=lambda s: None)  # fmt: skip


class Fixed:
    def __init__(self, body: Any) -> None:
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def send(self, request: Request, timeout: float) -> Response:
        return Response(200, {}, self.body)


@pytest.mark.parametrize(
    "body",
    [b"not json", [], {"rows": "x", "next_page": None}, {"rows": [1], "next_page": None},
     {"rows": [], "next_page": 1}, {"rows": [], "next_page": True}],
)
def test_a_bad_page_shape_is_dead_lettered_and_the_pull_goes_on(conn: sqlite3.Connection, tmp_path: Path,
                                                                 body: Any) -> None:  # fmt: skip
    plan = r.plan(tables(conn), plants=False)
    dlq = guard.DeadLetterQueue(tmp_path / "dlq.json")
    assert r.pull_billing(client(Fixed(body)), conn, set(), plan, dlq, Monitor()) == 0
    assert [v["reason"] for v in dlq.list().values()] == ["bad page shape"] * plan.pages


def test_an_empty_last_page_runs_no_seam_check(conn: sqlite3.Connection, tmp_path: Path) -> None:
    monitor = Monitor()
    plan = r.plan(tables(conn), plants=False)
    dlq = guard.DeadLetterQueue(tmp_path / "dlq.json")
    assert r.pull_billing(client(Fixed({"rows": [], "next_page": None})), conn, set(), plan, dlq, monitor) == 0
    assert monitor.seams == [] and dlq.list() == {}


def test_every_row_check(conn: sqlite3.Connection, tmp_path: Path) -> None:
    good = {"account_id": "acc-00000", "month": r.MONTH, "plan": "growth", "mrr": 2000, "status": "active"}
    rows = [dict(good, mrr="2000"), dict(good, month="2026-10-01"), dict(good, account_id="acc-nope"), good]
    dlq = guard.DeadLetterQueue(tmp_path / "dlq.json")
    plan = r.plan(tables(conn), plants=False)
    monitor = Monitor()
    n = r.pull_billing(client(Fixed({"rows": rows, "next_page": None})), conn, {"acc-00000"}, plan, dlq, monitor)
    assert n == 1  # the planted warehouse has no November rows yet
    assert sorted(v["reason"] for v in dlq.list().values()) == ["bad row shape", "unknown account", "wrong month"]
    assert monitor.seams == [("billing seam", False)]


def test_a_page_that_stays_down_stays_in_the_queue(conn: sqlite3.Connection, tmp_path: Path) -> None:
    plan = r.plan(tables(conn))
    dlq = guard.DeadLetterQueue(tmp_path / "dlq.json")
    dlq.put({"kind": "billing_page", "month": "2026-11", "page": 1}, "HTTP 503")
    dlq.put({"kind": "billing_page", "month": "2025-01", "page": 1}, "HTTP 503")  # another month: left alone
    down = Fixed(b"")
    down.send = lambda request, timeout: Response(503, {}, b"")  # type: ignore[method-assign]
    assert r.replay_billing(client(down), conn, set(), dlq, Monitor()) == 0
    assert len(dlq.list()) == 2
    assert r.replay_billing(client(r.MockBilling(plan)), conn, {"acc-00000"}, dlq, Monitor()) == 1  # only acc-00000 is known
    assert [v["item"]["month"] for v in dlq.list().values() if v["item"].get("kind") == "billing_page"] == ["2025-01"]


def test_the_mocks_refuse_other_paths() -> None:
    plan = r.plan({"accounts": [], "contacts": [], "touches": [], "billing": [
        {"account_id": "a", "month": r.PREVIOUS, "plan": "p", "mrr": 1, "status": "active"}]}, plants=False)
    assert r.MockBilling(plan).send(Request("GET", "https://billing.test/v1/other", {}), 1).status == 404
    assert r.MockBilling(plan).send(Request("GET", "https://billing.test/v1/invoices?month=2025-01&page=1", {}),
                                    1).status == 404  # fmt: skip
    assert r.MockEmail(plan).send(Request("GET", "https://email.test/v1/other", {}), 1).status == 404
    assert plan.campaigns == () and plan.deliveries == ()


@pytest.mark.parametrize("body", [b"nope", {"id": 1}, [{"id": 1}]])
def test_a_bad_campaigns_shape_fails(body: Any) -> None:
    with pytest.raises(CallFailed, match="bad campaigns shape"):
        r.campaigns(Client("email", r.EMAIL_BASE, r.POLICY, transport=Fixed(body), audit=guard.ListAudit(),
                           monitor=Monitor()))  # fmt: skip


def event(**kw: Any) -> dict[str, Any]:
    base = {"event_id": "e1", "kind": "email_sent", "campaign_id": "c1", "arm_id": "A", "sequence_step": 2,
            "email_hash": "h1", "at": "2026-11-29T11:00:00Z"}  # fmt: skip
    return {**base, **kw}


def deliver(conn: sqlite3.Connection, dlq: guard.DeadLetterQueue, body: Any, monitor: Monitor | None = None,
            **kw: Any) -> str:  # fmt: skip
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    stamp = str(int(NOW.timestamp()))
    headers = {"X-Timestamp": stamp, "X-Signature": webhooks.sign(r.DEMO_WEBHOOK_KEY, stamp, raw)}
    contacts = {"h1": {"contact_id": "k1", "account_id": "acc-00000"},
                "h2": {"contact_id": "k2", "account_id": "acc-gone"}}  # fmt: skip
    return r.receive(conn, headers, raw, secret=r.DEMO_WEBHOOK_KEY, now=NOW, campaigns=frozenset({"c1"}),
                     contacts=contacts, accounts={"acc-00000"}, dlq=dlq, monitor=monitor or Monitor(), **kw)  # fmt: skip


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b"{nope", "malformed json"),
        (b"[1, 2]", "malformed json"),
        ({"event_id": "e1"}, "bad event shape"),
        (event(sequence_step="2"), "bad event shape"),
        (event(campaign_id="c9"), "unknown campaign"),
        (event(email_hash="h9"), "unknown contact"),
        (event(email_hash="h2"), "orphan contact"),
    ],
)
def test_every_refusal_goes_to_the_queue_without_the_body(conn: sqlite3.Connection, tmp_path: Path, body: Any,
                                                          reason: str) -> None:  # fmt: skip
    dlq = guard.DeadLetterQueue(tmp_path / "dlq.json")
    assert deliver(conn, dlq, body) == "refused"
    (entry,) = dlq.list().values()
    assert entry["reason"] == reason and entry["item"]["kind"] == "webhook" and len(entry["item"]["body_sha256"]) == 64
    assert ("event_id" in entry["item"]) == (isinstance(body, dict) and "event_id" in body)


def test_forged_and_oversized_deliveries_are_counted_never_stored(conn: sqlite3.Connection, tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    dlq, monitor = guard.DeadLetterQueue(tmp_path / "dlq.json"), Monitor()
    raw = json.dumps(event()).encode()
    assert r.receive(conn, {"X-Timestamp": "1", "X-Signature": "sha256=0"}, raw, secret=r.DEMO_WEBHOOK_KEY, now=NOW,
                     campaigns=frozenset(), contacts={}, accounts=set(), dlq=dlq, monitor=monitor) == "forged"  # fmt: skip
    monkeypatch.setattr(r, "MAX_BODY", 10)
    assert deliver(conn, dlq, event(), monitor) == "forged"
    assert dlq.list() == {} and monitor.counters["webhooks_forged"] == 2


def test_a_delivery_lands_once_and_other_kinds_are_only_recorded(conn: sqlite3.Connection, tmp_path: Path) -> None:
    dlq = guard.DeadLetterQueue(tmp_path / "dlq.json")
    assert deliver(conn, dlq, event()) == "touch"
    assert deliver(conn, dlq, event()) == "duplicate"
    assert deliver(conn, dlq, event(event_id="e2", kind="email_replied")) == "recorded"
    (touch,) = [t for t in warehouse.rows(conn, "touches") if t["touch_id"].startswith("wh-")]
    assert touch == {"touch_id": "wh-e1", "account_id": "acc-00000", "contact_id": "k1", "channel": "email",
                     "campaign_id": "c1", "arm_id": "A", "sequence_step": 2, "at": "2026-11-29T11:00:00Z"}  # fmt: skip
    assert len(warehouse.rows(conn, "webhook_events")) == 2 and dlq.list() == {}


def test_the_stale_plant_is_an_hour_old() -> None:
    stale = sample_data.AS_OF - timedelta(hours=1)
    headers, body = r._delivery({"a": 1}, at=stale)
    assert webhooks.verify(r.DEMO_WEBHOOK_KEY, headers, body, now=NOW) == "stale timestamp"
