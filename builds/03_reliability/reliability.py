"""Build 3: connect the warehouse to outside systems without losing or doubling a record.

Two outside systems, both mocks here: a billing system the warehouse pulls the missing month from, and an email
platform it reads campaigns from and hears "sent" webhooks from. Every call goes through `gtm_guard.client.Client`
(guard, retry, idempotency key, monitor). Every record is checked at the seam: it lands exactly once, or it goes to
the dead-letter queue with a reason. Forged webhook deliveries are counted and alerted on, never stored.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import dq_checks as dq
import gtm_guard as guard
import sample_data
import warehouse
from gtm_guard import webhooks
from gtm_guard.client import CallFailed, Client, Monitor, Request, Response, TransientError, Transport

MONTH = "2026-11-01"
PREVIOUS = "2026-10-01"
MAX_BODY = 1024 * 1024
DEMO_WEBHOOK_KEY = b"demo-only-webhook-signing-key"  # a fixed demo value for the mocks, not a secret
BILLING_BASE = "https://billing.test"
EMAIL_BASE = "https://email.test"
POLICY = guard.Policy(reads={"billing": frozenset({"list_invoices"}), "email": frozenset({"list_campaigns"})},
                      targets={"billing.list_invoices": f"{BILLING_BASE}/v1/invoices",
                               "email.list_campaigns": f"{EMAIL_BASE}/v1/campaigns"})  # fmt: skip
BILLING_SCHEMA: dq.Schema = {"account_id": str, "month": str, "plan": str, "mrr": int, "status": str}
EVENT_SCHEMA: dq.Schema = {"event_id": str, "kind": str, "campaign_id": str, "arm_id": (str, type(None)),
                           "sequence_step": int, "email_hash": str, "at": str}  # fmt: skip


@dataclass(frozen=True)
class Plan:
    """What the mocks serve, and the answer the run must give."""

    billing_rows: tuple[dict[str, Any], ...]
    page_size: int
    pages: int
    billing_failures: Mapping[int, tuple[int | str, ...]]  # page -> responses before the good one
    campaigns: tuple[str, ...]
    email_failures: tuple[int, ...]  # campaigns responses before the good one
    deliveries: tuple[tuple[dict[str, str], bytes], ...]
    answer_key: Mapping[str, int]


def _scripted(entry: int | str) -> Response:
    if entry == "timeout":
        raise TransientError("network: timeout")
    return Response(int(entry), {"Retry-After": "3"} if entry == 429 else {}, b"")


def _json(status: int, data: Any) -> Response:
    return Response(status, {"Content-Type": "application/json"}, json.dumps(data).encode())


class MockBilling:
    """A Transport: GET /v1/invoices?month=&page=. Each scripted failure is served once."""

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.served: Counter[int] = Counter()

    def send(self, request: Request, timeout: float) -> Response:
        url = urlsplit(request.url)
        query = parse_qs(url.query)
        where = f"{url.scheme}://{url.netloc}{url.path}"
        if where != f"{BILLING_BASE}/v1/invoices" or query.get("month") != [MONTH[:7]]:
            return Response(404, {}, b"")
        page = int(query["page"][0])
        script = self.plan.billing_failures.get(page, ())
        n = self.served[page]
        self.served[page] += 1
        if n < len(script):
            return _scripted(script[n])
        size = self.plan.page_size
        rows = self.plan.billing_rows[(page - 1) * size : page * size]
        return _json(200, {"rows": list(rows), "next_page": page + 1 if page < self.plan.pages else None})


class MockEmail:
    """A Transport: GET /v1/campaigns."""

    def __init__(self, plan: Plan) -> None:
        self.plan = plan
        self.served = 0

    def send(self, request: Request, timeout: float) -> Response:
        if request.url != f"{EMAIL_BASE}/v1/campaigns":
            return Response(404, {}, b"")
        self.served += 1
        if self.served <= len(self.plan.email_failures):
            return _scripted(self.plan.email_failures[self.served - 1])
        return _json(200, [{"id": c, "name": f"Campaign {n}"} for n, c in enumerate(self.plan.campaigns, 1)])


def _delivery(event: Mapping[str, Any] | bytes, *, key: bytes = DEMO_WEBHOOK_KEY, at: datetime | None = None,
              tamper: bool = False) -> tuple[dict[str, str], bytes]:  # fmt: skip
    body = event if isinstance(event, bytes) else json.dumps(event, sort_keys=True).encode()
    stamp = str(int((at or sample_data.AS_OF).timestamp()))
    headers = {"X-Timestamp": stamp, "X-Signature": webhooks.sign(key, stamp, body)}
    return headers, body + b" " if tamper else body


def plan(
    tables: Mapping[str, Sequence[Mapping[str, Any]]], *, plants: bool = True, sent_to: Sequence[str] = ()
) -> Plan:
    """Everything the mocks serve, from the warehouse tables. Same tables, same plan."""
    rows = [dict(b, month=MONTH) for b in sorted(tables["billing"], key=lambda b: b["account_id"])
            if b["month"] == PREVIOUS]  # fmt: skip
    good = len(rows)
    size = max(5, good // 8)  # 50 on the 2,000-account sample: 8 full pages, so the failure script always applies
    bad_at: tuple[int, ...] = ()
    failures: dict[int, tuple[int | str, ...]] = {}
    if plants:
        bad_at = (size // 5, size * 6 + size * 3 // 5)  # rows 10 and 330 (pages 1 and 7) on the sample
        text_mrr, unknown = dict(rows[0], mrr="2000"), dict(rows[1], account_id="acc-gone-billing")
        rows.insert(bad_at[0], text_mrr)
        rows.insert(bad_at[1], unknown)
        failures = {2: (503,), 3: (429,), 5: ("timeout", "timeout"), 6: (503,) * 5}
    pages = -(-len(rows) // size)
    before_lost = sum(1 for i in range(len(rows)) if i // size + 1 in failures and i not in bad_at)

    accounts = {a["account_id"] for a in tables["accounts"]}
    contacts = {c["contact_id"]: c for c in tables["contacts"]}
    campaigns = tuple(sorted({str(t["campaign_id"]) for t in tables["touches"] if t["campaign_id"]}))
    sent = (sample_data.AS_OF - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    events: list[dict[str, Any]] = []
    for t in sorted(tables["touches"], key=lambda t: t["touch_id"]):
        c = contacts.get(t["contact_id"])
        if c is not None and c["account_id"] in accounts and len(events) < 60:
            events.append({"event_id": f"evt-{t['touch_id']}", "kind": "email_sent", "campaign_id": t["campaign_id"],
                           "arm_id": t["arm_id"], "sequence_step": min(3, t["sequence_step"] + 1),
                           "email_hash": c["email_hash"], "at": sent})  # fmt: skip
    for cid in sent_to:
        events.append({"event_id": f"evt-lead-{cid}", "kind": "email_sent", "campaign_id": campaigns[0], "arm_id": None,
                       "sequence_step": 1, "email_hash": contacts[cid]["email_hash"], "at": sent})  # fmt: skip
    deliveries = [_delivery(e) for e in events]
    if plants:
        first = events[0]
        deliveries += deliveries[:6]
        deliveries.append(_delivery(dict(first, event_id="evt-reply-1", kind="email_replied")))
        deliveries += [
            _delivery(dict(first, event_id="evt-forged-1"), key=b"some-other-signing-key-0001"),
            _delivery(dict(first, event_id="evt-forged-2"), tamper=True),
            _delivery(dict(first, event_id="evt-old-1"), at=sample_data.AS_OF - timedelta(hours=1)),
            _delivery(b"{not json"),
            _delivery({k: v for k, v in dict(first, event_id="evt-bad-1").items() if k != "email_hash"}),
            _delivery(dict(first, event_id="evt-bad-2", campaign_id="cmp-unknown")),
            _delivery(dict(first, event_id="evt-bad-3", email_hash=sample_data.email_hash("nobody@example.test"))),
        ]
    key = {"billing_rows": good, "billing_rows_dlq": len(bad_at), "touches": len(events),
           "duplicates": 6 if plants else 0, "recorded": int(plants), "forged": 3 if plants else 0,
           "webhooks_dlq": 4 if plants else 0, "dlq": len(bad_at) + (4 if plants else 0),
           "before_lost": before_lost, "before_doubled": 6 if plants else 0,
           "before_forged": 3 if plants else 0}  # fmt: skip
    return Plan(tuple(rows), size, pages, failures, campaigns, (503,) if plants else (), tuple(deliveries), key)


def _row_problem(row: Mapping[str, Any], accounts: set[str]) -> str | None:
    if not dq.matches_schema(row, BILLING_SCHEMA):
        return "bad row shape"
    if row["month"] != MONTH:
        return "wrong month"
    if row["account_id"] not in accounts:
        return "unknown account"
    return None


def _load_page(client: Client, conn: sqlite3.Connection, accounts: set[str], page: int, dlq: guard.DeadLetterQueue,
               monitor: Monitor) -> tuple[int, int | None]:  # fmt: skip
    resp = client.call("list_invoices", "GET", "/v1/invoices", params={"month": MONTH[:7], "page": str(page)})
    try:
        data = resp.json()
    except ValueError:
        data = None
    rows = data.get("rows") if isinstance(data, dict) else None
    nxt = data.get("next_page") if isinstance(data, dict) else None
    shape_ok = isinstance(rows, list) and all(isinstance(r, dict) for r in rows)
    if not shape_ok or not (nxt is None or (type(nxt) is int and nxt > page)):
        raise CallFailed(client.system, "list_invoices", 0, "bad page shape")
    assert isinstance(rows, list)  # for mypy: checked just above
    if rows:
        monitor.seam(dq.run_suite("billing seam", [
            dq.schema_valid_rate(rows, BILLING_SCHEMA, min_rate=1.0),
            dq.referential(rows, [{"account_id": a} for a in accounts], fk="account_id", pk="account_id"),
        ]))  # fmt: skip
    good = []
    for row in rows:
        problem = _row_problem(row, accounts)
        if problem:
            dlq.put({"kind": "billing_row", "row": row}, problem)
        else:
            good.append(row)
    return warehouse.load(conn, "billing", good, skip_existing=True), nxt


def pull_billing(client: Client, conn: sqlite3.Connection, accounts: set[str], plan: Plan, dlq: guard.DeadLetterQueue,
                 monitor: Monitor) -> int:  # fmt: skip
    """Fetch every page of the missing month. A failed page is dead-lettered and the pull goes on."""
    inserted, page = 0, 1
    while True:
        try:
            n, nxt = _load_page(client, conn, accounts, page, dlq, monitor)
        except CallFailed as err:
            dlq.put({"kind": "billing_page", "month": MONTH[:7], "page": page}, err.reason)
            # shortcut: pages are assumed contiguous with a known count, switch to the API's cursor when a real
            # billing API is wired.
            n, nxt = 0, page + 1 if page < plan.pages else None
        inserted += n
        if nxt is None:
            return inserted
        page = nxt


def replay_billing(client: Client, conn: sqlite3.Connection, accounts: set[str], dlq: guard.DeadLetterQueue,
                   monitor: Monitor) -> int:  # fmt: skip
    """Retry each dead-lettered page. It leaves the queue only if it loads."""
    inserted = 0

    def handler(item: Mapping[str, Any]) -> None:
        nonlocal inserted
        inserted += _load_page(client, conn, accounts, int(item["page"]), dlq, monitor)[0]

    for item_id, entry in dlq.list().items():
        if entry["item"].get("kind") == "billing_page" and entry["item"].get("month") == MONTH[:7]:
            with contextlib.suppress(CallFailed):  # still failing: it stays in the queue, and R1 keeps firing
                dlq.replay(item_id, handler)
    return inserted


def campaigns(client: Client) -> frozenset[str]:
    resp = client.call("list_campaigns", "GET", "/v1/campaigns")
    try:
        data = resp.json()
    except ValueError:
        data = None
    if not isinstance(data, list) or not all(isinstance(c, dict) and isinstance(c.get("id"), str) for c in data):
        raise CallFailed(client.system, "list_campaigns", 0, "bad campaigns shape")
    return frozenset(c["id"] for c in data)


def receive(
    conn: sqlite3.Connection,
    headers: Mapping[str, str],
    body: bytes,
    *,
    secret: bytes,
    now: datetime,
    campaigns: frozenset[str],
    contacts: Mapping[str, Mapping[str, Any]],
    accounts: set[str],
    dlq: guard.DeadLetterQueue,
    monitor: Monitor,
) -> str:
    """One webhook delivery: `touch`, `recorded`, `duplicate`, `forged` (counted, never stored) or `refused` (DLQ)."""
    digest = hashlib.sha256(body).hexdigest()

    def refuse(reason: str, event_id: object = None) -> str:
        item = {"kind": "webhook", "body_sha256": digest}
        if isinstance(event_id, str):
            item["event_id"] = event_id
        dlq.put(item, reason)  # the raw body is never stored
        return "refused"

    if len(body) > MAX_BODY or webhooks.verify(secret, headers, body, now=now) is not None:
        monitor.count("webhooks_forged")
        return "forged"
    try:
        event = json.loads(body)
    except ValueError:
        return refuse("malformed json")
    if not isinstance(event, dict):
        return refuse("malformed json")
    if not dq.matches_schema(event, EVENT_SCHEMA):
        return refuse("bad event shape", event.get("event_id"))
    eid = event["event_id"]
    if event["campaign_id"] not in campaigns:
        return refuse("unknown campaign", eid)
    contact = contacts.get(event["email_hash"])
    if contact is None:
        return refuse("unknown contact", eid)
    if contact["account_id"] not in accounts:
        return refuse("orphan contact", eid)
    with conn:
        cur = conn.execute("INSERT INTO webhook_events (system, event_id, kind, at) VALUES ('email', ?, ?, ?) "
                           "ON CONFLICT DO NOTHING", (eid, event["kind"], event["at"]))  # fmt: skip
        if cur.rowcount == 0:
            return "duplicate"
        if event["kind"] != "email_sent":
            return "recorded"  # shortcut: replies and other kinds are kept, not acted on, until Build 5 reads them
        conn.execute("INSERT INTO touches (touch_id, account_id, contact_id, channel, campaign_id, arm_id, "
                     "sequence_step, at) VALUES (?, ?, ?, 'email', ?, ?, ?, ?)",
                     (f"wh-{eid}", contact["account_id"], contact["contact_id"], event["campaign_id"],
                      event["arm_id"], event["sequence_step"], event["at"]))  # fmt: skip
    return "touch"


def ingest(
    conn: sqlite3.Connection,
    deliveries: Sequence[tuple[Mapping[str, str], bytes]],
    *,
    secret: bytes,
    now: datetime,
    campaigns: frozenset[str],
    contacts: Mapping[str, Mapping[str, Any]],
    accounts: set[str],
    dlq: guard.DeadLetterQueue,
    monitor: Monitor,
) -> Counter[str]:
    # shortcut: no HTTP listener; a web handler would call `receive` per request once webhooks go live.
    return Counter(receive(conn, h, b, secret=secret, now=now, campaigns=campaigns, contacts=contacts,
                           accounts=accounts, dlq=dlq, monitor=monitor) for h, b in deliveries)  # fmt: skip


def run(
    conn: sqlite3.Connection,
    plan: Plan,
    *,
    billing: Transport,
    email: Transport,
    dlq: guard.DeadLetterQueue,
    monitor: Monitor,
    audit: guard.AuditSink,
    sleep: Callable[[float], None],
) -> Counter[str]:
    """Pull billing, replay the queue, read campaigns, ingest the webhooks. Counts rows inserted and outcomes."""
    accounts = {a["account_id"] for a in warehouse.rows(conn, "accounts")}
    contacts = {c["email_hash"]: c for c in warehouse.rows(conn, "contacts")}

    def client(system: str, base: str, transport: Transport) -> Client:
        return Client(system, base, POLICY, transport=transport, audit=audit, monitor=monitor, sleep=sleep)

    bill, mail = client("billing", BILLING_BASE, billing), client("email", EMAIL_BASE, email)
    out: Counter[str] = Counter()
    out["inserted"] = pull_billing(bill, conn, accounts, plan, dlq, monitor)
    out["inserted"] += replay_billing(bill, conn, accounts, dlq, monitor)
    out.update(ingest(conn, plan.deliveries, secret=DEMO_WEBHOOK_KEY, now=sample_data.AS_OF, campaigns=campaigns(mail),
                      contacts=contacts, accounts=accounts, dlq=dlq, monitor=monitor))  # fmt: skip
    return out
