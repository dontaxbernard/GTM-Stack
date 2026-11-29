"""Build 5: route each inbound form or email to the right rep, with a context packet ready before the first call.

Each submission passes the stages below in order, and one that stops is counted under that stage's name, so the
counts add up. Enrichment (a Clay-shaped mock), the calendar and the CRM (mocks) are called through Build 3's
`gtm_guard.client.Client`: guard, retry, idempotency key and monitor. Reads are allowed; the CRM assignment and
the calendar hold are writes that need a person's yes. Every outside call has a worst-case time, and a call that
could overrun the latency budget is skipped for a fallback instead of making the rep wait.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import copilot
import dq_checks as dq
import gtm_guard as guard
import outbound
import sample_data
import warehouse
from email_validator import EmailNotValidError, validate_email
from gtm_guard.client import CallFailed, Client, Monitor, Request, Response, TransientError

ENRICH_BASE, CALENDAR_BASE, CRM_BASE = "https://enrich.test", "https://calendar.test", "https://crm.test"
POLICY = guard.Policy(
    reads={"enrichment": frozenset({"company_lookup"}), "calendar": frozenset({"free_slots"})},
    writes={"calendar": frozenset({"hold_slot"}), "crm": frozenset({"assign_lead"})},
    targets={"enrichment.company_lookup": f"{ENRICH_BASE}/v1/companies",
             "calendar.free_slots": f"{CALENDAR_BASE}/v1/calendars",
             "calendar.hold_slot": f"{CALENDAR_BASE}/v1/calendars", "crm.assign_lead": f"{CRM_BASE}/v1/leads"},
)  # fmt: skip
SUBMISSION_SCHEMA: dq.Schema = {"submission_id": str, "channel": str, "received_at": str, "email": str,
                                "message": str, "website": str}  # fmt: skip
CHANNELS = ("form", "email")
SDRS = ("sdr-01", "sdr-02", "sdr-03", "sdr-04")
TOPICS = {  # first match wins; anything else is "general"
    "support": ("log in", "login", "bug", "error", "support", "broken"),
    "demo": ("demo", "trial", "walkthrough"),
    "pricing": ("pricing", "price", "quote", "cost"),
}  # fmt: skip
INTENT = {"demo": 45, "pricing": 35, "general": 15}
QUALIFY_AT = 50
DUPLICATE_WINDOW = timedelta(hours=24)
BUDGET_S = 6.0  # received -> context packet ready, in simulated seconds of outside calls
MIN_LEAD = timedelta(minutes=15)  # the earliest slot offered is 15 minutes after the submission
SLOT_WINDOW = timedelta(days=2)
COUNTS = ("bad_shape", "redelivered", "spam", "invalid_email", "duplicate", "support", "nurture", "routed")
UNAVAILABLE: Mapping[str, Any] = {}  # enrichment could not answer in time (not the same as "not found")


class SimClock:
    """Simulated seconds: the mocks advance it by their latency, and Client's backoff sleeps on it."""

    def __init__(self) -> None:
        self.t = 0.0

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@dataclass(frozen=True)
class Outages:
    """What the mocks fail on: domains whose lookup times out, and SDRs whose calendar returns 503."""

    timeouts: frozenset[str] = frozenset()
    calendars_down: frozenset[str] = frozenset()


def _json(status: int, data: Any) -> Response:
    return Response(status, {"Content-Type": "application/json"}, json.dumps(data).encode())


class MockEnrichment:
    """A Transport over Build 2's Clay-shaped mock: GET /v1/companies?domain= -> columns, or null if not found."""

    LATENCY = 0.35

    def __init__(self, clock: SimClock, outages: Outages) -> None:
        self.clock, self.outages, self.lookup = clock, outages, outbound.MockEnrichment()

    def send(self, request: Request, timeout: float) -> Response:
        domain = request.url.partition("domain=")[2]
        if domain in self.outages.timeouts:
            self.clock.sleep(timeout)
            raise TransientError("network: timeout")
        self.clock.sleep(self.LATENCY)
        return _json(200, self.lookup.company(guard.Action("enrichment", "company_lookup", "GET", request.url), domain))


class MockCalendar:
    """A Transport: GET /v1/calendars/<rep>/free?from=&to= -> free 30-minute slots in working hours (UTC), and
    POST /v1/calendars/<rep>/holds."""

    LATENCY = 0.15

    def __init__(self, clock: SimClock, outages: Outages) -> None:
        self.clock, self.outages = clock, outages

    def send(self, request: Request, timeout: float) -> Response:
        self.clock.sleep(self.LATENCY)
        path, _, query = request.url.partition("?")
        rep = path.split("/")[-2]
        if rep in self.outages.calendars_down:
            return Response(503, {}, b"")
        if request.method == "POST":
            return Response(201, {}, b"")  # a hold, once a person approved it
        params = parse_qs(query)
        start, end = datetime.fromisoformat(params["from"][0]), datetime.fromisoformat(params["to"][0])
        slot = start.replace(minute=0 if start.minute == 0 else 30, second=0, microsecond=0)
        slot += timedelta(minutes=30) if slot < start else timedelta()
        free = []
        while slot < end:
            busy = hashlib.sha256(f"{rep}{slot.isoformat()}".encode()).digest()[0] % 3 == 0
            if slot.weekday() < 5 and 9 <= slot.hour < 17 and not busy:
                free.append(slot.strftime("%Y-%m-%dT%H:%M:%SZ"))
            slot += timedelta(minutes=30)
        return _json(200, free)


@dataclass(frozen=True)
class Lead:
    submission_id: str
    channel: str
    account_id: str | None
    topic: str
    score: int
    route: str  # "owner" (the account's rep) | "sdr"
    owner_id: str
    slot: str | None
    route_s: float
    context_s: float
    fallbacks: tuple[str, ...]  # an outside system failed or would have overrun the budget
    partial: tuple[str, ...]  # the packet is missing a part (a new account, or the copilot refused)
    packet: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True)
class Result:
    leads: tuple[Lead, ...]
    counts: Mapping[str, int]
    writes: Mapping[str, int]  # written / refused (no person's yes) / failed


def worst_case(client: Client) -> float:
    """The longest one call can take: every attempt times out, and every wait is the longest allowed."""
    return client.attempts * client.timeout + (client.attempts - 1) * client.backoff.max_delay


class MockCRM:
    """A Transport: POST /v1/leads. Keeps what reached it, so a test can prove a refused write never did."""

    def __init__(self) -> None:
        self.received: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.received.append(request)
        return Response(201, {}, b"")


def inbound_clients(
    clock: SimClock, outages: Outages, *, audit: guard.AuditSink, monitor: Monitor, crm: MockCRM,
    approve: Callable[[guard.Action], bool] | None = None, attempts: int = 2, timeout: float = 2.0,
    backoff: guard.Backoff = guard.Backoff(0.25, 2.0, 1.0),  # noqa: B008 (frozen, so sharing the default is safe)
) -> dict[str, Client]:  # fmt: skip
    """One client per system. The defaults are the inbound budget: 2 tries, 2 s timeout, waits of at most 1 s.
    With no `approve`, the CRM assignment and the calendar hold are refused and audited."""

    def client(system: str, base: str, transport: Any) -> Client:
        return Client(system, base, POLICY, transport=transport, audit=audit, monitor=monitor, approve=approve,
                      attempts=attempts, backoff=backoff, sleep=clock.sleep, timeout=timeout)  # fmt: skip

    return {"enrichment": client("enrichment", ENRICH_BASE, MockEnrichment(clock, outages)),
            "calendar": client("calendar", CALENDAR_BASE, MockCalendar(clock, outages)),
            "crm": client("crm", CRM_BASE, crm)}  # fmt: skip


def topic(message: str) -> str:
    text = message.lower()
    return next((t for t, words in TOPICS.items() if any(w in text for w in words)), "general")


def score(kind: str, company: Mapping[str, Any] | None, employees: int | None) -> int:
    """Build 2's fit and timing points on top of the inbound intent. Warehouse headcount stands in when
    enrichment is unavailable, so a known account keeps its fit points."""
    headcount = company.get("headcount") if company else employees
    fit = 25 if isinstance(headcount, int) and 50 <= headcount <= 1000 else 0
    timing = 15 if company and company.get("funding_stage") in ("series_a", "series_b") else 0
    return INTENT.get(kind, 0) + fit + timing


def sdr_for(email_hash: str, skip: Sequence[str] = ()) -> str | None:
    """The same person always gets the same SDR (no state to lose); `skip` moves on to the next one in order."""
    start = int(email_hash[:8], 16) % len(SDRS)
    order = SDRS[start:] + SDRS[:start]
    return next((s for s in order if s not in skip), None)


def _ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _when(value: str) -> datetime | None:
    """A received time with a time zone, or None. Stored in one UTC form, so times compare as text."""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def _enrich(client: Client, domain: str) -> Mapping[str, Any] | None:
    try:
        data = client.call("company_lookup", "GET", "/v1/companies", params={"domain": domain}).json()
    except (CallFailed, ValueError):
        return UNAVAILABLE
    return data if data is None or outbound._valid_company(data) else UNAVAILABLE


def _first_slot(client: Client, rep: str, received: datetime) -> str | None:
    """The first free slot at least 15 minutes out, within two days. None if the calendar can't say."""
    start = received + MIN_LEAD
    params = {"from": start.isoformat(), "to": (start + SLOT_WINDOW).isoformat()}
    try:
        free = client.call("free_slots", "GET", f"/v1/calendars/{rep}/free", params=params).json()
    except (CallFailed, ValueError):
        return None
    ok = isinstance(free, list) and all(isinstance(s, str) for s in free)
    return min(free) if ok and free else None


def _packet(corpus: copilot.Corpus, model: copilot.MockModel, account_id: str | None, company: Mapping[str, Any] | None,
            kind: str, likely: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:  # fmt: skip
    """Account brief, prior touchpoints and likely objection, from Build 4's copilot. A new account gets what
    enrichment knows, and the warehouse-wide most common loss reason, marked partial."""
    head = {"topic": kind, "company": dict(company) if company else None}
    acc = corpus.accounts.get(account_id or "")
    if acc is None:
        reason = likely.get("*")
        return head | {"brief": None, "touchpoints": None, "objection": {"likely": reason, "answer": None}}, [
            "new account: no warehouse history"
        ]
    reason = likely.get(str(acc["segment_id"]), likely.get("*"))
    asks = {"brief": {"task": "research", "account_id": account_id},
            "touchpoints": {"task": "call_prep", "account_id": account_id},
            "objection": {"task": "objection", "account_id": account_id,
                          "objection": copilot.REASONS.get(reason or "", "")}}  # fmt: skip
    answers = {k: copilot.ask(corpus, model, a) for k, a in asks.items()}
    out = head | answers
    out["objection"] = dict(answers["objection"], likely=reason)
    return out, [f"copilot refused: {k}" for k, a in answers.items() if a["refused"]]


def likely_objections(tables: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, str]:
    """Per segment, the most common loss reason (ties by name); "*" is the warehouse-wide one."""
    segment = {a["account_id"]: a["segment_id"] for a in tables["accounts"]}
    lost = [(segment.get(o["account_id"]), o["loss_reason"]) for o in tables["opportunities"] if o.get("loss_reason")]
    by: dict[str, Counter[str]] = {"*": Counter(r for _, r in lost)}
    for seg, r in lost:
        by.setdefault(str(seg), Counter())[r] += 1
    return {k: min(c, key=lambda r: (-c[r], r)) for k, c in by.items() if c}


def _seen(conn: sqlite3.Connection, submission_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM inbound_leads WHERE submission_id = ?", (submission_id,)).fetchone()
    return row is not None


def _recent_from(conn: sqlite3.Connection, email_hash: str, received: str) -> str | None:
    """An earlier submission from the same person within the duplicate window, if any."""
    since = _ts(datetime.fromisoformat(received) - DUPLICATE_WINDOW)
    row = conn.execute("SELECT submission_id FROM inbound_leads WHERE email_hash = ? AND received_at >= ? AND "
                       "received_at <= ? AND duplicate_of IS NULL ORDER BY received_at, submission_id LIMIT 1",
                       (email_hash, since, received)).fetchone()  # fmt: skip
    return None if row is None else str(row[0])


def _save(conn: sqlite3.Connection, row: Mapping[str, Any], touch: Mapping[str, Any] | None) -> None:
    warehouse.load(conn, "inbound_leads", [row], skip_existing=True)
    if touch is not None:
        warehouse.load(conn, "touches", [touch], skip_existing=True)


def process(
    conn: sqlite3.Connection,
    submissions: Sequence[Mapping[str, Any]],
    *,
    clients: Mapping[str, Client],
    clock: SimClock,
    corpus: copilot.Corpus,
    model: copilot.MockModel,
    dlq: guard.DeadLetterQueue,
    monitor: Monitor,
    budget: float | None = BUDGET_S,
) -> Result:
    """Handle each submission once, oldest first. Every outcome is saved in `inbound_leads`, so a redelivery is
    recognised and a re-run changes nothing. A known contact's submission is saved as a touch, which keeps
    Build 2 from cold-emailing someone who just wrote in."""
    tables = {t: warehouse.rows(conn, t) for t in ("accounts", "contacts", "opportunities")}
    accounts = {a["account_id"]: a for a in tables["accounts"]}
    by_domain: dict[str, str] = {}
    for a in sorted(tables["accounts"], key=lambda a: a["account_id"]):  # duplicates are Build 1's job: oldest id wins
        by_domain.setdefault(str(a["domain"]), str(a.get("merged_into") or a["account_id"]))
    contacts = {c["email_hash"]: c for c in tables["contacts"] if c["account_id"] in accounts}
    won_or_open = {o["account_id"] for o in tables["opportunities"] if o.get("outcome") == "won"
                   or o.get("stage") != "closed"}  # fmt: skip
    likely = likely_objections(tables)
    counts = dict.fromkeys(("submissions", *COUNTS), 0)
    counts["submissions"] = len(submissions)
    writes = {"written": 0, "refused": 0, "failed": 0}
    leads: list[Lead] = []

    def fits(elapsed: float, client: Client) -> bool:
        return budget is None or elapsed + worst_case(client) <= budget

    valid = []
    for s in submissions:
        if not dq.matches_schema(s, SUBMISSION_SCHEMA) or s["channel"] not in CHANNELS or not _when(s["received_at"]):
            sid = s.get("submission_id") if isinstance(s, Mapping) else None
            dlq.put({"kind": "inbound", "submission_id": sid if isinstance(sid, str) else None}, "bad submission shape")
            counts["bad_shape"] += 1
        else:
            valid.append(dict(s, received_at=_ts(_when(s["received_at"]) or sample_data.AS_OF)))
    # An empty batch fails this seam too: a form feed that delivers nothing is usually broken.
    ok = bool(submissions) and len(valid) == len(submissions)
    monitor.seam(dq.run_suite("inbound intake", [dq.CheckResult(
        "submission_valid_rate", ok, len(valid) / max(1, len(submissions)), 1.0,
        f"{len(valid)} of {len(submissions)} submissions well formed")]))  # fmt: skip
    for s in sorted(valid, key=lambda s: (s["received_at"], s["submission_id"])):
        sid, received = s["submission_id"], s["received_at"]
        row: dict[str, Any] = {"submission_id": sid, "channel": s["channel"], "received_at": received,
                               "email_hash": None, "domain": None, "account_id": None, "topic": None,
                               "score": None, "outcome": "", "owner_id": None, "duplicate_of": None}  # fmt: skip
        if _seen(conn, sid):
            counts["redelivered"] += 1
            continue
        if s["website"]:  # the hidden form field only bots fill in
            counts["spam"] += 1
            _save(conn, row | {"outcome": "spam"}, None)
            continue
        try:
            address = validate_email(s["email"], check_deliverability=False, test_environment=True).normalized.lower()
        except EmailNotValidError:
            counts["invalid_email"] += 1
            _save(conn, row | {"outcome": "invalid_email"}, None)
            continue
        email_hash, domain = sample_data.email_hash(address), address.rsplit("@", 1)[1]
        kind, account_id = topic(s["message"]), by_domain.get(domain)
        row |= {"email_hash": email_hash, "domain": domain, "account_id": account_id, "topic": kind}
        contact = contacts.get(email_hash)
        touch = None if contact is None else {
            "touch_id": f"inb-{sid}", "account_id": contact["account_id"], "contact_id": contact["contact_id"],
            "channel": f"inbound_{s['channel']}", "campaign_id": None, "arm_id": None, "sequence_step": None,
            "at": received}  # fmt: skip
        if (first := _recent_from(conn, email_hash, received)) is not None:
            counts["duplicate"] += 1
            _save(conn, row | {"outcome": "duplicate", "duplicate_of": first}, touch)
            continue
        if kind == "support":
            counts["support"] += 1
            _save(conn, row | {"outcome": "support"}, touch)
            continue

        clock.t, fallbacks = 0.0, []
        company = _enrich(clients["enrichment"], domain) if fits(0.0, clients["enrichment"]) else UNAVAILABLE
        if company is UNAVAILABLE:
            fallbacks.append("enrichment unavailable")
            dlq.put({"kind": "enrichment", "submission_id": sid}, "enrichment unavailable")
        acc = accounts.get(account_id or "")
        points = score(kind, company, acc.get("employees") if acc else None)
        row["score"] = points
        existing = acc is not None and (account_id in won_or_open or acc.get("owner_id"))
        if not existing and points < QUALIFY_AT and not (company is UNAVAILABLE and kind != "general"):
            counts["nurture"] += 1  # an unavailable lookup never nurtures a demo or pricing request: a rep sees it
            _save(conn, row | {"outcome": "nurture"}, touch)
            continue

        owner = acc.get("owner_id") if acc else None
        route = "owner" if owner else "sdr"
        rep = str(owner or sdr_for(email_hash))
        route_s, when, slot, tried = clock.t, datetime.fromisoformat(received), None, [rep]
        while True:
            if not fits(clock.t, clients["calendar"]):
                fallbacks.append("calendar skipped: over the latency budget")
                break
            if (slot := _first_slot(clients["calendar"], rep, when)) is not None:
                break
            nxt = sdr_for(email_hash, tried) if route == "sdr" else None
            if nxt is None:
                fallbacks.append("no slot found: the rep books by hand")
                break
            fallbacks.append(f"no slot from {rep}: moved to {nxt}")
            rep = nxt
            tried.append(nxt)
        packet, partial = _packet(corpus, model, account_id, company if company is not UNAVAILABLE else None, kind,
                                  likely)  # fmt: skip
        context_s = clock.t
        for client, op, path, body in (
            (clients["crm"], "assign_lead", "/v1/leads", {"submission_id": sid, "owner_id": rep, "route": route}),
            (clients["calendar"], "hold_slot", f"/v1/calendars/{rep}/holds", {"submission_id": sid, "slot": slot}),
        ):
            if op == "hold_slot" and slot is None:
                continue
            try:
                client.call(op, "POST", path, body=body)
                writes["written"] += 1
            except guard.GuardRefused:
                writes["refused"] += 1
            except CallFailed:  # an approved write that failed waits in the queue; the lead is still routed
                writes["failed"] += 1
                dlq.put({"kind": op, "submission_id": sid}, f"{op} failed")
        counts["routed"] += 1
        _save(conn, row | {"outcome": "routed", "owner_id": rep}, touch)
        leads.append(Lead(sid, s["channel"], account_id, kind, points, route, rep, slot, round(route_s, 2),
                          round(context_s, 2), tuple(fallbacks), tuple(partial), packet))  # fmt: skip
    return Result(tuple(leads), counts, writes)


def percentile(values: Sequence[float], p: float) -> float:
    """Nearest rank: the smallest value with at least p of the values at or below it."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def report(result: Result, monitor: Monitor, dlq_depth: int) -> dict[str, Any]:
    ctx = [lead.context_s for lead in result.leads]
    route = [lead.route_s for lead in result.leads]
    return {"counts": dict(result.counts), "writes": dict(result.writes), "applied": False,
            "latency_s": {"route_p50": percentile(route, 0.5), "route_p95": percentile(route, 0.95),
                          "context_p50": percentile(ctx, 0.5), "context_p95": percentile(ctx, 0.95),
                          "context_max": max(ctx, default=0.0), "budget": BUDGET_S,
                          "over_budget": sum(c > BUDGET_S for c in ctx)},
            "fallbacks": dict(Counter(f.split(":")[0] for lead in result.leads for f in lead.fallbacks)),
            "partial": dict(Counter(p.split(":")[0] for lead in result.leads for p in lead.partial)),
            "monitor": monitor.report(dlq_depth),
            "leads": [{k: v for k, v in asdict(lead).items() if k != "packet"} for lead in result.leads]}  # fmt: skip


# --- sample submissions ---------------------------------------------------------------------------------------

MESSAGES = {
    "demo": "Could we get a demo for our team this week?",
    "pricing": "What does pricing look like for about 200 seats?",
    "general": "Tell me more about how this works.",
    "support": "I can't log in to my account since this morning.",
}


def address_of(contact: Mapping[str, Any], domain: str) -> str | None:
    """Recover a sample contact's address from its hash (sample data only: `first.k@domain`, first from WORDS)."""
    k = str(contact["contact_id"]).rsplit("-", 1)[1]
    for first in sample_data.WORDS:
        address = f"{first}.{k}@{domain}"
        if sample_data.email_hash(address) == contact["email_hash"]:
            return address
    return None


@dataclass(frozen=True)
class Sample:
    submissions: tuple[dict[str, Any], ...]
    outages: Outages
    answer_key: Mapping[str, Any]


def sample(tables: Mapping[str, Sequence[Mapping[str, Any]]], *, plants: bool = True,
           known: Sequence[str] = ()) -> Sample:  # fmt: skip
    """One day of submissions from the warehouse: people at known accounts, at new companies, and (planted) the
    known contacts in `known`, redeliveries, repeats on the other channel, bots, bad addresses and outages."""
    live = sorted((a for a in tables["accounts"] if not a.get("merged_into") and not a["account_id"].startswith(
        "acc-d")), key=lambda a: a["account_id"])  # fmt: skip
    n = max(20, len(live) // 10)
    kinds = ("demo", "pricing", "general", "demo", "support")
    start = sample_data.AS_OF - timedelta(hours=24)
    subs: list[dict[str, Any]] = []

    def add(email: str, kind: str, i: int, channel: str = "", at: datetime | None = None,
            **extra: Any) -> dict[str, Any]:  # fmt: skip
        sub = {"submission_id": f"in-{len(subs):05d}", "channel": channel or CHANNELS[i % 2],
               "received_at": _ts(at or start + timedelta(minutes=6 * len(subs))), "email": email,
               "message": MESSAGES[kind], "website": ""} | extra  # fmt: skip
        subs.append(sub)
        return sub

    step = max(1, len(live) // n)
    for i in range(n):
        acc = live[(i * step) % len(live)]
        if i % 3 == 2:
            add(f"buyer.{i}@newco-{i:04d}.test", kinds[i % 5], i)
        else:
            add(f"inbound.{i}@{acc['domain']}", kinds[i % 5], i)
    key: dict[str, Any] = {"known_contacts": [], "redelivered": 0, "duplicate": 0, "spam": 0, "invalid_email": 0,
                           "bad_shape": 0, "enrichment_timeouts": [], "calendars_down": []}  # fmt: skip
    outages = Outages()
    if plants:
        domains = {a["account_id"]: a["domain"] for a in tables["accounts"]}
        cons = {c["contact_id"]: c for c in tables["contacts"]}
        for cid in known:
            address = address_of(cons[cid], domains[cons[cid]["account_id"]])
            if address is not None:
                add(address, "demo", 0)
                key["known_contacts"].append(cid)
        first = list(subs)
        for sub in first[:3]:
            subs.append(dict(sub))  # the form vendor delivered it again: same submission id
        key["redelivered"] = 3
        for sub in [s for s in first if not s["email"].startswith("buyer.")][:3]:
            again = datetime.fromisoformat(sub["received_at"]) + timedelta(minutes=30)
            add(sub["email"], "demo", 1, "email" if sub["channel"] == "form" else "form", again)
        key["duplicate"] = 3
        for i in range(2):
            add(f"bot.{i}@newco-bot.test", "demo", i, website="http://spam.test")
        key["spam"] = 2
        for i in range(2):
            add(f"not-an-address-{i}", "demo", i)
        key["invalid_email"] = 2
        subs.append({"channel": "form", "email": "x@y.test"})
        subs.append({"submission_id": "in-bad", "channel": "fax", "received_at": _ts(start), "email": "x@y.test",
                     "message": "", "website": ""})  # fmt: skip
        key["bad_shape"] = 2
        # Outages hit new companies asking for a demo or pricing: they are routed even when enrichment is down.
        new = sorted({s["email"].rsplit("@", 1)[1] for s in first if s["email"].startswith("buyer.")
                      and topic(s["message"]) in ("demo", "pricing")})  # fmt: skip
        # The calendar that goes down is the SDR of the first new company that qualifies, so the outage is always hit.
        lookup = outbound.MockEnrichment()
        hit = [s for s in first if s["email"].startswith("buyer.") and topic(s["message"]) in ("demo", "pricing")
               and s["email"].rsplit("@", 1)[1] not in new[:2] and score(topic(s["message"]), lookup.company(
                   guard.Action("enrichment", "company_lookup", "GET", ENRICH_BASE), s["email"].rsplit("@", 1)[1]),
                   None) >= QUALIFY_AT]  # fmt: skip
        down = sdr_for(sample_data.email_hash(hit[0]["email"])) if hit else SDRS[0]
        key["enrichment_timeouts"], key["calendars_down"] = new[:2], [down]
        outages = Outages(frozenset(new[:2]), frozenset({str(down)}))
    return Sample(tuple(subs), outages, key)
