"""Bring-your-own enrichment: the business's own Clay, Apollo, People Data Labs or ZoomInfo account.

`Enricher.company(domain)` asks each enabled provider in priority order (a waterfall) and returns headcount and
funding stage, each from the first provider that has it, with the provider named per field. Answers are cached
per provider for 30 days, so a domain is paid for once per window. Only firmographics are kept: no people, no
emails, no raw replies.

Clay has no lookup API: a Clay table sends rows to GTM Stack (its HTTP API column), `receive_clay` stores them,
and the Clay provider answers from what was received. Sending domains to a Clay table (its webhook) is a write,
so it waits for a person's yes like every other write.

The enricher has the shapes outbound (`lookup`, its enrichment callable) and inbound (`transport`, its enrichment
Client's transport) take, so either build can use it without changes once a run is pointed at it.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client, Request, Response
from gtm_stack.quality import dedupe

STAGES = ("none", "seed", "series_a", "series_b", "series_c")
CACHE_FOR = timedelta(days=30)
MAX_HEADCOUNT = 10_000_000
CLAY_HOST = "api.clay.com"
MIN_RECEIVE_SECRET = 24


class MockEnrichment:
    """Clay-shaped: a domain in, firmographic columns out (or None when not found). Same answer every time. The
    stand-in for a real provider in the sample-data runs and tests."""

    def company(self, action: guard.Action, domain: str) -> dict[str, Any] | None:
        d = hashlib.sha256(domain.encode()).digest()
        if d[0] % 25 == 0:
            return None  # not found, about 1 domain in 25
        return {"headcount": 10 + int.from_bytes(d[1:3], "big") % 4991, "funding_stage": STAGES[d[3] % 5]}


def valid_company(c: object) -> bool:
    """A usable firmographic answer: a whole, non-negative headcount and one of the five funding stages."""
    if not isinstance(c, Mapping):
        return False
    h = c.get("headcount")
    return isinstance(h, int) and not isinstance(h, bool) and h >= 0 and c.get("funding_stage") in STAGES


def funding_stage(value: object) -> str | None:
    """A provider's funding text in outbound's five stages ("Series B" -> series_b; Series C and later -> series_c;
    public, acquired or bootstrapped -> none). None when there is no usable value."""
    if not isinstance(value, str) or not value.strip():
        return None
    v = " ".join(value.casefold().replace("_", " ").replace("-", " ").split())
    if v in ("pre seed", "seed", "angel"):
        return "seed"
    if v.startswith("series "):
        letter = v.removeprefix("series ")[:1]
        return {"a": "series_a", "b": "series_b"}.get(letter, "series_c" if letter.isalpha() else None)
    if v in ("ipo", "public", "acquired", "private equity", "bootstrapped", "none", "debt financing", "grant"):
        return "none"
    return None


def headcount(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        n = int(float(value))
    except (ValueError, OverflowError):  # OverflowError: "inf" or 1e999 from a provider or a Clay row
        return None
    return n if 0 < n <= MAX_HEADCOUNT else None


def _domain(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    host = dedupe.ascii_host(value.strip().lower().split("://", 1)[-1].split("/", 1)[0]).removeprefix("www.")
    return host if "." in host and len(host) <= 253 and all(ch.isalnum() or ch in ".-" for ch in host) else None


Answer = tuple[int | None, str | None] | None  # (headcount, funding stage), or None for "not found"


# --- providers --------------------------------------------------------------------------------------------------


def _apollo_lookup(c: Client, domain: str) -> Answer:
    org = (c.call("organization_enrich", "GET", "/api/v1/organizations/enrich", params={"domain": domain}).json()
           or {}).get("organization")  # fmt: skip
    if not isinstance(org, Mapping):
        return None
    return headcount(org.get("estimated_num_employees")), funding_stage(org.get("latest_funding_stage"))


def _apollo_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    _apollo_lookup(c, "apollo.io")
    return "apollo: key accepted"


def _pdl_lookup(c: Client, domain: str) -> Answer:
    try:
        body = c.call("company_enrich", "GET", "/v5/company/enrich", params={"website": domain}).json()
    except CallFailed as err:
        if err.status == 404:  # PDL answers "no match" with 404
            return None
        raise
    if not isinstance(body, Mapping):
        return None
    return headcount(body.get("employee_count")), funding_stage(body.get("latest_funding_stage"))


def _pdl_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    _pdl_lookup(c, "peopledatalabs.com")
    return "pdl: key accepted"


def _zoominfo_lookup(c: Client, domain: str) -> Answer:
    """ZoomInfo's GTM API (JSON:API). It has employee counts but no funding stage, so that field is left to the
    next provider."""
    query = {"outputFields": ["employeeCount"], "matchCompanyInput": [{"companyWebsite": domain}]}
    body = c.call("enrich_company", "POST", "/gtm/data/v1/companies/enrich",
                  body={"data": {"type": "CompanyEnrich", "attributes": query}}).json()
    data = body.get("data") if isinstance(body, Mapping) else None
    if isinstance(data, Mapping):  # some replies wrap the list once more
        data = data.get("data")
    first = data[0] if isinstance(data, list) and data and isinstance(data[0], Mapping) else None
    attrs = first.get("attributes") if first is not None else None
    if not isinstance(attrs, Mapping):
        return None
    return headcount(attrs.get("employeeCount")), None


def _zoominfo_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    _zoominfo_lookup(c, "zoominfo.com")
    return "zoominfo: token accepted"


def _clay_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    """No call: Clay has nothing harmless to read. Checks the webhook URL and the receive secret instead."""
    _check_clay(s)
    return "clay: settings look right; Clay is not called until a person approves a send"


def _clay_url(url: str) -> str:
    """The path of a Clay table's webhook URL; anything not on Clay's host over https is refused."""
    parts = urlsplit(url.strip())
    if parts.scheme != "https" or parts.hostname != CLAY_HOST or not parts.path.startswith("/v3/sources/webhook/"):
        raise ig.IntegrationError("clay: webhook_url must be a Clay table webhook (https://api.clay.com/v3/...)")
    return parts.path


def _check_fill_gaps(settings: Mapping[str, str]) -> None:
    if settings.get("fill_gaps", "off") not in ("on", "off"):
        raise ig.IntegrationError("fill_gaps must be on or off")


ig.register(ig.Provider(
    "apollo", "enrichment", "Apollo", "https://api.apollo.io", ("api_key",),
    reads={"organization_enrich": "/api/v1/organizations/enrich"}, test=_apollo_test,
    headers=lambda s: {"X-Api-Key": s["api_key"]}, test_cost="1 company credit", paid=True,
    settings=("fill_gaps",), check_settings=_check_fill_gaps))  # fmt: skip
ig.register(ig.Provider(
    "pdl", "enrichment", "People Data Labs", "https://api.peopledatalabs.com", ("api_key",),
    reads={"company_enrich": "/v5/company/enrich"}, test=_pdl_test, headers=lambda s: {"X-Api-Key": s["api_key"]},
    test_cost="1 company credit", paid=True,
    settings=("fill_gaps",), check_settings=_check_fill_gaps))  # fmt: skip
ig.register(ig.Provider(
    "zoominfo", "enrichment", "ZoomInfo (experimental)", "https://api.zoominfo.com", ("access_token",),
    reads={"enrich_company": "/gtm/data/v1/companies/enrich"}, post_reads=frozenset({"enrich_company"}),
    test=_zoominfo_test, headers=lambda s: {"Authorization": f"Bearer {s['access_token']}",
                                            "Content-Type": "application/vnd.api+json"},
    test_cost="1 company credit", paid=True,
    settings=("fill_gaps",), check_settings=_check_fill_gaps))  # fmt: skip
ig.register(ig.Provider(
    "clay", "enrichment", "Clay", f"https://{CLAY_HOST}", ("webhook_url", "receive_secret"),
    reads={}, writes={"send_row": "/v3/sources/webhook"}, test=_clay_test, headers=lambda s: {}))  # fmt: skip

LOOKUPS: dict[str, Callable[[Client, str], Answer]] = {
    "apollo": _apollo_lookup, "pdl": _pdl_lookup, "zoominfo": _zoominfo_lookup}  # fmt: skip


# --- Clay in and out --------------------------------------------------------------------------------------------


def _check_clay(s: Mapping[str, str]) -> None:
    if len(s["receive_secret"]) < MIN_RECEIVE_SECRET:
        raise ig.IntegrationError(f"clay: receive_secret must be at least {MIN_RECEIVE_SECRET} characters")
    _clay_url(s["webhook_url"])


def clay_secrets(conn: sqlite3.Connection, tenant: str, env: Mapping[str, str] | None = None) -> dict[str, str]:
    s = ig.secrets(ig.get(conn, tenant, "clay"), env)
    _check_clay(s)
    return s


def receive_clay(conn: sqlite3.Connection, tenant: str, headers: Mapping[str, str], body: bytes, *,
                 now: datetime, env: Mapping[str, str] | None = None) -> tuple[int, str]:  # fmt: skip
    """One row from a Clay table's HTTP API column: (HTTP status, reason). Clay sends the business's receive
    secret in an `X-GTM-Secret` header. Only domain, headcount and funding stage are kept; every other column
    (names, emails, notes) is dropped unread, so no personal data is stored."""
    c = ig.get(conn, tenant, "clay")
    if not c.enabled:
        return 403, "clay is not turned on"
    secret = clay_secrets(conn, tenant, env)["receive_secret"]
    sent = {k.lower(): v for k, v in headers.items()}.get("x-gtm-secret", "")
    if not hmac.compare_digest(sent.encode(), secret.encode()):
        return 401, "bad secret"
    try:
        row = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return 400, "not json"
    if not isinstance(row, Mapping) or (domain := _domain(row.get("domain") or row.get("website"))) is None:
        return 400, "no domain"
    n = headcount(next((row[k] for k in ("headcount", "employee_count", "employees") if k in row), None))
    stage = funding_stage(row.get("funding_stage") or row.get("latest_funding_stage"))
    _store(conn, tenant, "clay", domain, (n, stage), now)
    return 200, "stored"


def send_to_clay(conn: sqlite3.Connection, tenant: str, domains: Sequence[str], *, transport: Any,
                 audit: guard.AuditSink, monitor: Any, approve: Callable[[guard.Action], bool] | None = None,
                 env: Mapping[str, str] | None = None) -> dict[str, int]:  # fmt: skip
    """Send account domains (only the domain) to the business's Clay table to be enriched. A write: refused and
    audited unless a person approves it."""
    c = ig.get(conn, tenant, "clay")
    if not c.enabled:
        raise ig.IntegrationError("clay is not turned on")
    path = _clay_url(clay_secrets(conn, tenant, env)["webhook_url"])
    client = ig.client(c, transport=transport, audit=audit, monitor=monitor, approve=approve, env=env)
    out = {"sent": 0, "refused": 0, "failed": 0, "skipped": 0}
    for raw in domains:
        domain = _domain(raw)
        if domain is None:
            out["skipped"] += 1
            continue
        try:
            client.call("send_row", "POST", path, body={"domain": domain})
            out["sent"] += 1
        except guard.GuardRefused:
            out["refused"] += 1
        except CallFailed:
            out["failed"] += 1
    return out


# --- the waterfall ----------------------------------------------------------------------------------------------


class Unavailable(RuntimeError):
    """Every enabled provider failed (as opposed to answering "not found")."""


def _store(conn: sqlite3.Connection, tenant: str, name: str, domain: str, answer: Answer, now: datetime) -> None:
    n, stage = answer if answer is not None else (None, None)
    with conn:
        conn.execute("DELETE FROM enrichment_cache WHERE tenant = ? AND provider = ? AND domain = ?",
                     (tenant, name, domain))  # fmt: skip
        conn.execute("INSERT INTO enrichment_cache (tenant, provider, domain, fetched_at, found, headcount, "
                     "funding_stage) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (tenant, name, domain, now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                      int(answer is not None), n, stage))  # fmt: skip


def _cached(conn: sqlite3.Connection, tenant: str, name: str, domain: str, now: datetime,
            max_age: timedelta | None) -> tuple[bool, Answer]:  # fmt: skip
    row = conn.execute("SELECT * FROM enrichment_cache WHERE tenant = ? AND provider = ? AND domain = ?",
                       (tenant, name, domain)).fetchone()  # fmt: skip
    if row is None:
        return False, None
    at = datetime.strptime(row["fetched_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if max_age is not None and now - at > max_age:
        return False, None
    return True, ((row["headcount"], row["funding_stage"]) if row["found"] else None)


DAILY_LIMIT = 200  # paid lookups per provider per day unless the business sets `daily_limit`


def _paid_today(conn: sqlite3.Connection, tenant: str, name: str, now: datetime) -> int:
    day = now.astimezone(UTC).strftime("%Y-%m-%d")
    row = conn.execute("SELECT COUNT(*) AS n FROM enrichment_cache WHERE tenant = ? AND provider = ? AND "
                       "fetched_at LIKE ?", (tenant, name, day + "%")).fetchone()  # fmt: skip
    return int(row["n"])


def daily_limit(c: ig.Connection) -> int:
    return int(c.settings.get("daily_limit", DAILY_LIMIT))


def fills_gaps(c: ig.Connection) -> bool:
    """`fill_gaps=on`: this provider is also paid to fill a funding stage the providers before it left empty."""
    return c.settings.get("fill_gaps", "off") == "on"


class Enricher:
    """The business's enabled enrichment providers as one lookup. `clients` builds each provider's Client once.

    Paid lookups stop as soon as a headcount is found (later providers can still fill the funding stage from
    their cache or from Clay, at no cost, or with a paid lookup when they have `fill_gaps=on`), each provider
    is held to its daily limit, and a caller with a time budget gets no new paid lookup once it is spent."""

    def __init__(self, conn: sqlite3.Connection, tenant: str, clients: Callable[[ig.Connection], Client], *,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC), max_age: timedelta = CACHE_FOR,
                 clock: Callable[[], float] = time.monotonic) -> None:  # fmt: skip
        self.conn, self.tenant, self.now, self.max_age, self.clock = conn, tenant, now, max_age, clock
        self.order = ig.connections(conn, tenant, "enrichment", enabled_only=True)
        self._factory = clients
        self._clients: dict[str, Client] = {}
        self.failures: dict[str, int] = {}
        self.skipped: dict[str, int] = {}  # paid lookups not sent: daily limit reached or time budget spent

    def _client(self, c: ig.Connection) -> Client:
        if c.provider.name not in self._clients:
            self._clients[c.provider.name] = self._factory(c)
        return self._clients[c.provider.name]

    def _skip(self, name: str) -> None:
        self.skipped[name] = self.skipped.get(name, 0) + 1

    def company(self, raw_domain: str, *, budget: float | None = None) -> dict[str, Any] | None:
        """{"headcount", "funding_stage", "sources"} or None when no provider knows the company's headcount.
        Raises Unavailable when no provider could answer at all (every paid lookup failed or was not sent), so a
        caller can tell "unknown" from "down"."""
        domain = _domain(raw_domain)
        if domain is None or not self.order:
            return None
        deadline = None if budget is None else self.clock() + budget
        got: dict[str, Any] = {}
        sources: dict[str, str] = {}
        answered = 0
        for c in self.order:
            name, now = c.provider.name, self.now()
            # Clay's answers only ever come from rows it sent, so they never expire here.
            hit, answer = _cached(self.conn, self.tenant, name, domain, now, None if name == "clay" else self.max_age)
            if not hit:
                if name not in LOOKUPS or ("headcount" in got and not fills_gaps(c)):
                    continue  # nothing received from Clay yet, or no need to pay for a second opinion
                if _paid_today(self.conn, self.tenant, name, now) >= daily_limit(c) or (
                        deadline is not None and self.clock() >= deadline):  # fmt: skip
                    self._skip(name)
                    continue
                try:
                    answer = LOOKUPS[name](self._client(c), domain)
                except (CallFailed, guard.GuardRefused, ig.IntegrationError, ValueError, KeyError, TypeError,
                        AttributeError, OSError):  # fmt: skip
                    self.failures[name] = self.failures.get(name, 0) + 1
                    continue
                _store(self.conn, self.tenant, name, domain, answer, now)
            answered += 1
            for key, value in zip(("headcount", "funding_stage"), answer or (None, None), strict=True):
                if value is not None and key not in got:
                    got[key], sources[key] = value, name
            if len(got) == 2:
                break
        if "headcount" not in got:
            if answered == 0 and (self.failures or self.skipped):
                raise Unavailable(domain)
            # A stage with no headcount can't be scored or routed, so it is reported as "not found".
            return None
        # A missing stage counts as "none" (no timing points), never a guess.
        return {"headcount": got["headcount"], "funding_stage": got.get("funding_stage", "none"),
                "sources": sources}  # fmt: skip

    def lookup(self, action: guard.Action, domain: str) -> dict[str, Any] | None:
        """Outbound's enrichment callable. A provider outage reads as "not found", which outbound counts."""
        try:
            return self.company(domain)
        except Unavailable:
            return None

    def transport(self, *, paid: bool = True) -> EnrichmentTransport:
        return EnrichmentTransport(self, paid=paid)


class EnrichmentTransport:
    """Inbound's enrichment Client sends `GET /v1/companies?domain=...`; this answers it from the waterfall: the
    company as JSON, `null` when not found, and 503 when every provider is down (so inbound uses its fallback).
    With `paid` off, no paid lookup starts: cached answers only."""

    def __init__(self, enricher: Enricher, *, paid: bool = True) -> None:
        self.enricher, self.paid = enricher, paid

    def send(self, request: Request, timeout: float) -> Response:
        domain = (parse_qs(urlsplit(request.url).query).get("domain") or [""])[0]
        try:
            # Inbound's timeout is the time budget: no new paid lookup starts once it is spent.
            company = self.enricher.company(domain, budget=timeout if self.paid else 0)
        except Unavailable:
            if not self.paid:  # nothing cached and no lookup allowed: not found, not an outage
                return Response(200, {"Content-Type": "application/json"}, b"null")
            return Response(503, {}, b"")
        if company is not None:
            company = {k: company[k] for k in ("headcount", "funding_stage")}
        return Response(200, {"Content-Type": "application/json"}, json.dumps(company).encode())

