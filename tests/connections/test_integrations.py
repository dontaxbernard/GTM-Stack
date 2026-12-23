import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import enrichment as en
from gtm_stack import inbound, outbound
from gtm_stack.cli import connect as cli
from gtm_stack.core.client import CallFailed, Client, Monitor, Request, Response
from gtm_stack.data import sample_data, warehouse

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
ENV = {"GTM_ACME_APOLLO_KEY": "a-key", "GTM_ACME_PDL_KEY": "p-key", "GTM_ACME_ZI_TOKEN": "zi-tok",
       "GTM_ACME_CLAY_URL": "https://api.clay.com/v3/sources/webhook/pull-in-data-from-a-webhook-abc",
       "GTM_ACME_CLAY_SECRET": "s" * 32}  # fmt: skip
REFS = {"apollo": {"api_key": "env:GTM_ACME_APOLLO_KEY"}, "pdl": {"api_key": "env:GTM_ACME_PDL_KEY"},
        "zoominfo": {"access_token": "env:GTM_ACME_ZI_TOKEN"},
        "clay": {"webhook_url": "env:GTM_ACME_CLAY_URL", "receive_secret": "env:GTM_ACME_CLAY_SECRET"}}  # fmt: skip

Route = tuple[int, Any] | Callable[[Request], tuple[int, Any]]


class Fake:
    """Answers by URL path; records every request so a test can prove what was (or was not) sent."""

    def __init__(self, routes: Mapping[str, Route] | None = None) -> None:
        self.routes = dict(routes or {})
        self.sent: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        route = self.routes.get(urlsplit(request.url).path, (404, None))
        status, body = route(request) if callable(route) else route
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return Response(status, {}, raw)


APOLLO_OK: dict[str, Route] = {
    "/api/v1/organizations/enrich": (200, {"organization": {"estimated_num_employees": 240,
                                                            "latest_funding_stage": "Series B"}})}  # fmt: skip


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def make_client(transport: Fake, monitor: Monitor | None = None) -> Callable[[ig.Connection], Client]:
    return lambda c: ig.client(c, transport=transport, audit=guard.ListAudit(), monitor=monitor or Monitor(),
                               env=ENV, sleep=lambda s: None, attempts=1)  # fmt: skip


def on(conn: sqlite3.Connection, name: str, transport: Fake, priority: int = 100) -> None:
    ig.connect(conn, "acme", name, REFS[name], priority=priority)
    ok, detail = ig.test(conn, "acme", name, transport=transport, audit=guard.ListAudit(), monitor=Monitor(),
                         env=ENV, sleep=lambda s: None)  # fmt: skip
    assert ok, detail
    ig.enable(conn, "acme", name)


# --- the lifecycle ------------------------------------------------------------------------------------------------


def test_connect_test_enable_disable_disconnect_in_order(conn: sqlite3.Connection) -> None:
    fake = Fake(APOLLO_OK)
    c = ig.connect(conn, "acme", "apollo", REFS["apollo"], priority=5)
    assert (c.enabled, c.status, c.priority) == (False, "untested", 5)
    with pytest.raises(ig.IntegrationError, match="passing test"):
        ig.enable(conn, "acme", "apollo")
    assert ig.test(conn, "acme", "apollo", transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV) == (
        True, "apollo: key accepted")
    assert fake.sent[0].headers["X-Api-Key"] == "a-key"  # the key only ever travels in the header
    assert ig.enable(conn, "acme", "apollo").enabled
    assert not ig.disable(conn, "acme", "apollo").enabled
    stored = conn.execute("SELECT secret_refs FROM integrations").fetchone()[0]
    assert "a-key" not in stored and json.loads(stored) == {"api_key": "env:GTM_ACME_APOLLO_KEY"}
    en._store(conn, "acme", "apollo", "acme.com", (10, "seed"), NOW)
    ig.disconnect(conn, "acme", "apollo")
    assert not conn.execute("SELECT 1 FROM integrations").fetchall()
    assert not conn.execute("SELECT 1 FROM enrichment_cache").fetchall()
    assert [e["event"] for e in ig.events(conn, "acme")] == ["connected", "tested", "enabled", "disabled",
                                                             "disconnected"]  # fmt: skip
    assert "a-key" not in json.dumps(ig.events(conn, "acme"))


def test_reconnecting_replaces_the_old_settings_and_starts_untested(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK))
    # Same references and settings: only the priority changes, so no paid re-test is needed.
    c = ig.connect(conn, "acme", "apollo", REFS["apollo"], priority=7)
    assert (c.enabled, c.status, c.priority) == (True, "ok", 7)
    assert ig.events(conn, "acme")[-1]["event"] == "priority set"
    c = ig.connect(conn, "acme", "apollo", {"api_key": "env:GTM_ACME_OTHER_KEY"})
    assert (c.enabled, c.status, c.secret_refs) == (False, "untested", {"api_key": "env:GTM_ACME_OTHER_KEY"})


@pytest.mark.parametrize(("name", "refs", "kw", "match"), [
    ("nope", {}, {}, "unknown provider"),
    ("apollo", {}, {}, "needs secrets api_key"),
    ("apollo", {"api_key": "sk-live-123"}, {}, "must be a reference"),  # a value, not a reference
    ("apollo", {"api_key": "env:lower"}, {}, "must be a reference"),
    ("apollo", {"api_key": "env:GTM_ACME_K1"}, {"settings": {"x": "1"}}, "settings must be text"),
    ("apollo", {"api_key": "env:GTM_ACME_K1"}, {"priority": 1001}, "priority"),
    ("apollo", {"api_key": "env:GTM_BETA_K1"}, {}, "starting GTM_ACME_"),  # another business's variable
    ("apollo", {"api_key": "env:APOLLO_KEY"}, {}, "starting GTM_ACME_"),
    ("apollo", {"api_key": "env:GTM_ACME_K1"}, {"settings": {"daily_limit": "-1"}}, "daily_limit"),
    ("apollo", {"api_key": "env:GTM_ACME_K1"}, {"settings": {"daily_limit": "100001"}}, "daily_limit"),
    ("apollo", {"api_key": "env:GTM_ACME_K1"}, {"settings": {"daily_limit": "\u0663"}}, "daily_limit"),
    ("clay", REFS["clay"], {"settings": {"daily_limit": "5"}}, "settings must be text"),  # Clay isn't paid per call
])  # fmt: skip
def test_connect_refuses_bad_input_and_never_a_raw_key(conn: sqlite3.Connection, name: str, refs: dict[str, str],
                                                       kw: dict[str, Any], match: str) -> None:  # fmt: skip
    with pytest.raises(ig.IntegrationError, match=match):
        ig.connect(conn, "acme", name, refs, **kw)
    assert not conn.execute("SELECT 1 FROM integrations").fetchall()


def test_bad_tenant_missing_connection_and_missing_secret_are_refused(conn: sqlite3.Connection) -> None:
    with pytest.raises(ig.IntegrationError, match="tenant"):
        ig.connect(conn, "Acme Corp", "apollo", REFS["apollo"])
    with pytest.raises(ig.IntegrationError, match="not connected"):
        ig.get(conn, "acme", "apollo")
    c = ig.connect(conn, "acme", "apollo", REFS["apollo"])
    with pytest.raises(ig.IntegrationError, match="env:GTM_ACME_APOLLO_KEY is not set"):
        ig.secrets(c, {"GTM_ACME_APOLLO_KEY": "  "})
    ok, detail = ig.test(conn, "acme", "apollo", transport=Fake(), audit=guard.ListAudit(), monitor=Monitor(), env={})
    assert not ok and detail == "apollo: env:GTM_ACME_APOLLO_KEY is not set"


def test_secrets_default_to_the_process_environment(conn: sqlite3.Connection,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setenv("GTM_ACME_APOLLO_KEY", "from-env")
    assert ig.secrets(ig.connect(conn, "acme", "apollo", REFS["apollo"])) == {"api_key": "from-env"}


@pytest.mark.parametrize(("routes", "detail"), [
    ({"/api/v1/organizations/enrich": (401, {})}, "apollo: HTTP 401 (check the key)"),
    ({"/api/v1/organizations/enrich": (500, {})}, "apollo: HTTP 500"),
    ({"/api/v1/organizations/enrich": (200, b"<html>")}, "apollo: JSONDecodeError"),  # never echoed
])  # fmt: skip
def test_a_failed_test_says_why_and_turns_the_provider_off(conn: sqlite3.Connection, routes: dict[str, Route],
                                                           detail: str) -> None:  # fmt: skip
    on(conn, "apollo", Fake(APOLLO_OK))
    ok, got = ig.test(conn, "acme", "apollo", transport=Fake(routes), audit=guard.ListAudit(), monitor=Monitor(),
                      env=ENV, sleep=lambda s: None)  # fmt: skip
    assert (ok, got) == (False, detail)
    c = ig.get(conn, "acme", "apollo")
    assert (c.enabled, c.status) == (False, "failed")


def test_connections_are_ordered_by_priority_and_filtered(conn: sqlite3.Connection) -> None:
    on(conn, "pdl", Fake({"/v5/company/enrich": (404, {})}), priority=20)
    on(conn, "apollo", Fake(APOLLO_OK), priority=10)
    ig.connect(conn, "acme", "zoominfo", REFS["zoominfo"])
    assert [c.provider.name for c in ig.connections(conn, "acme")] == ["apollo", "pdl", "zoominfo"]
    assert [c.provider.name for c in ig.connections(conn, "acme", "enrichment", enabled_only=True)] == ["apollo",
                                                                                                         "pdl"]
    assert ig.connections(conn, "acme", "calendar") == [] and ig.connections(conn, "other") == []


def test_an_enable_gate_can_hold_a_kind_back(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    ig.connect(conn, "acme", "apollo", REFS["apollo"])
    ig.test(conn, "acme", "apollo", transport=Fake(APOLLO_OK), audit=guard.ListAudit(), monitor=Monitor(), env=ENV)
    monkeypatch.setitem(ig.ENABLE_GATES, "enrichment", lambda conn, c: "evals have not passed")
    with pytest.raises(ig.IntegrationError, match="evals have not passed"):
        ig.enable(conn, "acme", "apollo")
    monkeypatch.setitem(ig.ENABLE_GATES, "enrichment", lambda conn, c: None)
    assert ig.enable(conn, "acme", "apollo").enabled


def test_a_provider_with_a_custom_endpoint_takes_the_businesss_own_address(conn: sqlite3.Connection,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    own = ig.Provider("selfhosted", "enrichment", "Self-hosted", "https://default.test", ("api_key",),
                      {"company": "/v1/company"}, test=lambda c, s, o: str(c.call("company", "GET", "/v1/company").json()),
                      headers=lambda s: {"X-Key": s["api_key"]}, custom_endpoint=True)  # fmt: skip
    monkeypatch.setitem(ig.REGISTRY, "selfhosted", own)
    refs = {"api_key": "env:GTM_ACME_APOLLO_KEY"}
    for bad in ("http://plain.test", "https://x.test/?q=1", "https://user@x.test", ""):
        with pytest.raises(ig.IntegrationError, match="base_url"):
            ig.connect(conn, "acme", "selfhosted", refs, settings={"base_url": bad})
    c = ig.connect(conn, "acme", "selfhosted", refs, settings={"base_url": "https://models.acme.test"})
    assert ig.base_url(c) == "https://models.acme.test"
    fake = Fake({"/v1/company": (200, "ok")})
    assert ig.test(conn, "acme", "selfhosted", transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV)[0]
    assert fake.sent[0].url == "https://models.acme.test/v1/company"


def test_register_refuses_bad_or_duplicate_providers() -> None:
    p = ig.REGISTRY["apollo"]
    for bad in (p, ig.Provider("x", "crm", "X", "https://x.test", (), {}, test=lambda c, s, o: "", headers=dict),
                ig.Provider("Bad Name", "llm", "X", "https://x.test", (), {}, test=lambda c, s, o: "", headers=dict)):
        with pytest.raises(ValueError, match="bad or duplicate"):
            ig.register(bad)


def test_each_provider_can_only_make_its_declared_calls() -> None:
    zi = ig.REGISTRY["zoominfo"].policy()
    post = guard.Action("zoominfo", "enrich_company", "POST", "https://api.zoominfo.com/gtm/data/v1/companies/enrich")
    assert guard.decide(post, zi).rule_id == "GG8"  # a read the API only takes as POST
    assert guard.decide(guard.Action("zoominfo", "enrich_company", "DELETE", post.target), zi).rule_id == "GG4"
    assert guard.decide(guard.Action("zoominfo", "enrich_company", "POST", "https://evil.test/gtm/data/v1/companies/enrich"),
                        zi).rule_id == "GG7"  # fmt: skip
    apollo = ig.REGISTRY["apollo"].policy()
    assert guard.decide(guard.Action("apollo", "organization_enrich", "POST",
                                     "https://api.apollo.io/api/v1/organizations/enrich"), apollo).rule_id == "GG4"
    clay = ig.REGISTRY["clay"].policy()
    send = guard.Action("clay", "send_row", "POST", "https://api.clay.com/v3/sources/webhook/x")
    assert guard.decide(send, clay).decision is guard.Decision.ASK  # a write: a person decides


# --- providers ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "stage"), [
    ("Series A", "series_a"), ("series_b", "series_b"), ("Series-D", "series_c"), ("Series Unknown", "series_c"),
    ("Pre-Seed", "seed"), ("Angel", "seed"), ("IPO", "none"), ("Acquired", "none"), ("Series ", None),
    ("Series 1", None), ("", None), (None, None), ("Venture (Round not Specified)", None), (3, None),
])  # fmt: skip
def test_funding_stages_map_to_builds_five_stages(raw: object, stage: str | None) -> None:
    assert en.funding_stage(raw) == stage


@pytest.mark.parametrize(("raw", "n"), [(240, 240), (240.7, 240), ("1200", 1200), ("12k", None), (0, None),
                                        (-5, None), (True, None), (None, None), (20_000_000, None),
                                        ("inf", None), (float("inf"), None), ("1e999", None), ("nan", None)])  # fmt: skip
def test_headcount_takes_only_a_sane_number(raw: object, n: int | None) -> None:
    assert en.headcount(raw) == n


def test_apollo_reads_one_organization(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK))
    fake = Fake(APOLLO_OK)
    got = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW).company("https://www.Acme.com/about")
    assert got == {"headcount": 240, "funding_stage": "series_b",
                   "sources": {"headcount": "apollo", "funding_stage": "apollo"}}  # fmt: skip
    assert parse_qs(urlsplit(fake.sent[-1].url).query) == {"domain": ["acme.com"]}
    for body in ({"organization": None}, None):
        assert en._apollo_lookup(make_client(Fake({"/api/v1/organizations/enrich": (200, body)}))(
            ig.get(conn, "acme", "apollo")), "acme.com") is None  # fmt: skip


def test_pdl_no_match_is_not_found_and_other_errors_fail(conn: sqlite3.Connection) -> None:
    on(conn, "pdl", Fake({"/v5/company/enrich": (200, {"employee_count": 80, "latest_funding_stage": "seed"})}))
    c = ig.get(conn, "acme", "pdl")
    assert en._pdl_lookup(make_client(Fake({"/v5/company/enrich": (404, {})}))(c), "x.com") is None
    assert en._pdl_lookup(make_client(Fake({"/v5/company/enrich": (200, [1])}))(c), "x.com") is None
    with pytest.raises(CallFailed):
        en._pdl_lookup(make_client(Fake({"/v5/company/enrich": (402, {})}))(c), "x.com")


ZI = "/gtm/data/v1/companies/enrich"


def test_zoominfo_posts_a_json_api_query_with_the_businesss_token(conn: sqlite3.Connection) -> None:
    fake = Fake({ZI: (200, {"data": [{"type": "Company", "attributes": {"employeeCount": 900}}]})})
    on(conn, "zoominfo", fake)
    got = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW).company("zi.com")
    assert got == {"headcount": 900, "funding_stage": "none", "sources": {"headcount": "zoominfo"}}
    sent = fake.sent[-1]
    assert sent.method == "POST" and sent.headers["Authorization"] == "Bearer zi-tok"
    assert sent.headers["Content-Type"] == "application/vnd.api+json"
    attrs = json.loads(sent.body or b"")["data"]["attributes"]
    assert attrs["matchCompanyInput"] == [{"companyWebsite": "zi.com"}]
    c = ig.get(conn, "acme", "zoominfo")
    nested = {"data": {"data": [{"attributes": {"employeeCount": "45"}}]}}
    assert en._zoominfo_lookup(make_client(Fake({ZI: (200, nested)}))(c), "zi.com") == (45, None)
    bodies: list[Any] = [{"data": []}, {"data": [{"attributes": None}]}, {"data": ["x"]}, [], {"data": {"data": None}}]
    for body in bodies:
        assert en._zoominfo_lookup(make_client(Fake({ZI: (200, body)}))(c), "zi.com") is None


# --- Clay ---------------------------------------------------------------------------------------------------------


def clay_on(conn: sqlite3.Connection) -> None:
    on(conn, "clay", Fake())


def test_clay_rows_are_received_with_the_secret_and_keep_only_firmographics(conn: sqlite3.Connection) -> None:
    clay_on(conn)
    good = {"X-GTM-Secret": ENV["GTM_ACME_CLAY_SECRET"]}
    row = {"website": "https://Acme.com", "employee_count": "310", "latest_funding_stage": "Series A",
           "email": "jo@acme.example", "full_name": "Jo Doe"}  # fmt: skip
    assert en.receive_clay(conn, "acme", good, json.dumps(row).encode(), now=NOW, env=ENV) == (200, "stored")
    stored = [dict(r) for r in conn.execute("SELECT * FROM enrichment_cache")]
    assert stored == [{"tenant": "acme", "provider": "clay", "domain": "acme.com", "fetched_at": "2026-11-29T12:00:00Z",
                       "found": 1, "headcount": 310, "funding_stage": "series_a"}]  # fmt: skip
    assert "jo@" not in json.dumps(stored) and "Jo Doe" not in json.dumps(stored)
    later = en.Enricher(conn, "acme", make_client(Fake()), now=lambda: NOW + timedelta(days=400))
    assert later.company("acme.com") == {"headcount": 310, "funding_stage": "series_a",
                                         "sources": {"headcount": "clay", "funding_stage": "clay"}}  # fmt: skip
    assert later.company("unknown.com") is None  # nothing received for it: not found, never "down"


@pytest.mark.parametrize(("headers", "body", "want"), [
    ({}, b"{}", (401, "bad secret")),
    ({"x-gtm-secret": "s" * 31}, b"{}", (401, "bad secret")),
    ({"x-gtm-secret": "s" * 32}, b"\xff", (400, "not json")),
    ({"x-gtm-secret": "s" * 32}, b"[1]", (400, "no domain")),
    ({"x-gtm-secret": "s" * 32}, b'{"domain": "not a domain"}', (400, "no domain")),
    ({"x-gtm-secret": "s" * 32}, b'{"domain": 7}', (400, "no domain")),
])  # fmt: skip
def test_clay_refuses_a_bad_secret_or_row(conn: sqlite3.Connection, headers: dict[str, str], body: bytes,
                                          want: tuple[int, str]) -> None:  # fmt: skip
    clay_on(conn)
    assert en.receive_clay(conn, "acme", headers, body, now=NOW, env=ENV) == want
    assert not conn.execute("SELECT 1 FROM enrichment_cache").fetchall()


def test_clay_is_refused_while_off_and_with_weak_settings(conn: sqlite3.Connection) -> None:
    ig.connect(conn, "acme", "clay", REFS["clay"])
    assert en.receive_clay(conn, "acme", {}, b"{}", now=NOW, env=ENV) == (403, "clay is not turned on")
    with pytest.raises(ig.IntegrationError, match="not turned on"):
        en.send_to_clay(conn, "acme", ["a.com"], transport=Fake(), audit=guard.ListAudit(), monitor=Monitor(),
                        env=ENV)  # fmt: skip
    with pytest.raises(ig.IntegrationError, match="at least 24"):
        en.clay_secrets(conn, "acme", {**ENV, "GTM_ACME_CLAY_SECRET": "short"})
    for url in ("http://api.clay.com/v3/sources/webhook/x", "https://evil.test/v3/sources/webhook/x",
                "https://api.clay.com/v1/other"):
        with pytest.raises(ig.IntegrationError, match="Clay table webhook"):
            en.clay_secrets(conn, "acme", {**ENV, "GTM_ACME_CLAY_URL": url})


def test_sending_to_clay_waits_for_a_persons_yes(conn: sqlite3.Connection) -> None:
    clay_on(conn)
    fake, audit = Fake({urlsplit(ENV["GTM_ACME_CLAY_URL"]).path: (200, {})}), guard.ListAudit()
    out = en.send_to_clay(conn, "acme", ["acme.com", "beta.io"], transport=fake, audit=audit, monitor=Monitor(),
                          env=ENV)  # fmt: skip
    assert out == {"sent": 0, "refused": 2, "failed": 0, "skipped": 0} and not fake.sent
    assert {r["rule_id"] for r in audit.records} == {"GG6"}  # a write, refused without a yes
    out = en.send_to_clay(conn, "acme", ["acme.com", "bad domain"], transport=fake, audit=audit, monitor=Monitor(),
                          env=ENV, approve=lambda a: True)  # fmt: skip
    assert out == {"sent": 1, "refused": 0, "failed": 0, "skipped": 1}
    assert json.loads(fake.sent[0].body or b"") == {"domain": "acme.com"}  # only the domain leaves
    down = Fake({urlsplit(ENV["GTM_ACME_CLAY_URL"]).path: (400, {})})
    assert en.send_to_clay(conn, "acme", ["acme.com"], transport=down, audit=audit, monitor=Monitor(), env=ENV,
                           approve=lambda a: True)["failed"] == 1  # fmt: skip


# --- the waterfall ------------------------------------------------------------------------------------------------


def test_the_waterfall_pays_until_it_has_a_headcount_then_fills_the_stage_for_free(conn: sqlite3.Connection) -> None:
    routes = {"/api/v1/organizations/enrich": (200, {"organization": {"latest_funding_stage": "Seed"}}),
              "/v5/company/enrich": (200, {"employee_count": 99, "latest_funding_stage": "Series A"})}  # fmt: skip
    fake = Fake(routes)
    on(conn, "apollo", Fake(APOLLO_OK), priority=1)
    on(conn, "pdl", Fake({"/v5/company/enrich": (404, {})}), priority=2)
    on(conn, "zoominfo", Fake({"/gtm/data/v1/companies/enrich": (200, {"data": []})}), priority=3)
    e = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW)
    # Apollo has a stage but no headcount, so People Data Labs is asked; ZoomInfo is never paid for.
    assert e.company("acme.com") == {"headcount": 99, "funding_stage": "seed",
                                     "sources": {"funding_stage": "apollo", "headcount": "pdl"}}  # fmt: skip
    assert [urlsplit(r.url).path for r in fake.sent] == ["/api/v1/organizations/enrich", "/v5/company/enrich"]
    # A later provider's cached stage still fills a gap at no cost.
    fake.routes["/api/v1/organizations/enrich"] = (200, {"organization": {"estimated_num_employees": 75}})
    en._store(conn, "acme", "pdl", "beta.com", (80, "series_b"), NOW)
    assert e.company("beta.com") == {"headcount": 75, "funding_stage": "series_b",
                                     "sources": {"headcount": "apollo", "funding_stage": "pdl"}}  # fmt: skip
    assert len(fake.sent) == 3


def test_fill_gaps_pays_a_later_provider_for_a_missing_stage_only_when_switched_on(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK), priority=1)
    ig.connect(conn, "acme", "pdl", REFS["pdl"], settings={"fill_gaps": "on", "daily_limit": "1"}, priority=2)
    ig.test(conn, "acme", "pdl", transport=Fake({"/v5/company/enrich": (404, {})}), audit=guard.ListAudit(),
            monitor=Monitor(), env=ENV)  # fmt: skip
    ig.enable(conn, "acme", "pdl")
    on(conn, "zoominfo", Fake({"/gtm/data/v1/companies/enrich": (200, {"data": []})}), priority=3)
    fake = Fake({"/api/v1/organizations/enrich": (200, {"organization": {"estimated_num_employees": 40}}),
                 "/v5/company/enrich": (200, {"employee_count": 99, "latest_funding_stage": "Series A"})})
    e = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW)
    # Apollo has the headcount but no stage: PDL (fill_gaps=on) is paid for the stage only; its headcount is not
    # used. ZoomInfo (off) is never paid for.
    assert e.company("acme.com") == {"headcount": 40, "funding_stage": "series_a",
                                     "sources": {"headcount": "apollo", "funding_stage": "pdl"}}  # fmt: skip
    assert [urlsplit(r.url).path for r in fake.sent] == ["/api/v1/organizations/enrich", "/v5/company/enrich"]
    # Its daily limit still holds (the test's lookup counted too), and a skipped gap fill is not "unavailable".
    assert e.company("beta.com") == {"headcount": 40, "funding_stage": "none", "sources": {"headcount": "apollo"}}
    assert e.skipped == {"pdl": 1} and len(fake.sent) == 3
    # A failed gap fill is not retried and the headcount still stands.
    fake.routes["/v5/company/enrich"] = (503, {})
    later = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW + timedelta(days=1))
    assert later.company("gamma.com") == {"headcount": 40, "funding_stage": "none",
                                          "sources": {"headcount": "apollo"}}  # fmt: skip
    assert later.failures == {"pdl": 1} and len(fake.sent) == 5
    assert en.fills_gaps(ig.get(conn, "acme", "pdl")) and not en.fills_gaps(ig.get(conn, "acme", "zoominfo"))


@pytest.mark.parametrize("value", ["yes", "ON", "true", ""])
def test_fill_gaps_must_be_on_or_off(conn: sqlite3.Connection, value: str) -> None:
    with pytest.raises(ig.IntegrationError, match="apollo: fill_gaps must be on or off"):
        ig.connect(conn, "acme", "apollo", REFS["apollo"], settings={"fill_gaps": value})
    assert ig.connect(conn, "acme", "apollo", REFS["apollo"], settings={"fill_gaps": "off"})
    with pytest.raises(ig.IntegrationError, match="settings must be text"):
        ig.connect(conn, "acme", "clay", REFS["clay"], settings={"fill_gaps": "on"})  # Clay is never paid for


def test_a_stage_without_a_headcount_is_not_found_not_a_bad_record(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK))
    fake = Fake({"/api/v1/organizations/enrich": (200, {"organization": {"latest_funding_stage": "Series A"}})})
    assert en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW).company("acme.com") is None


def test_each_paid_provider_is_held_to_its_daily_limit(conn: sqlite3.Connection) -> None:
    ig.connect(conn, "acme", "apollo", REFS["apollo"], settings={"daily_limit": "2"})
    ig.test(conn, "acme", "apollo", transport=Fake(APOLLO_OK), audit=guard.ListAudit(), monitor=Monitor(), env=ENV)
    ig.enable(conn, "acme", "apollo")
    fake = Fake(APOLLO_OK)
    e = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW)
    assert e.company("a.com") and e.company("b.com")  # the test's lookup was apollo.io, today: 3 used of 2
    with pytest.raises(en.Unavailable):
        e.company("c.com")
    assert e.skipped == {"apollo": 1} and len(fake.sent) == 2 and e.company("a.com")  # cached answers still serve
    assert en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW + timedelta(days=1)).company("c.com")
    assert en.daily_limit(ig.get(conn, "acme", "apollo")) == 2


def test_no_paid_lookup_starts_once_the_time_budget_is_spent(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK), priority=1)
    on(conn, "pdl", Fake({"/v5/company/enrich": (404, {})}), priority=2)
    ticks = iter([0.0, 0.1, 5.0])  # start, before apollo, before pdl
    fake = Fake({"/api/v1/organizations/enrich": (503, {}), "/v5/company/enrich": (200, {"employee_count": 9})})
    e = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW, clock=lambda: next(ticks))
    with pytest.raises(en.Unavailable):
        e.company("acme.com", budget=2.0)
    assert e.failures == {"apollo": 1} and e.skipped == {"pdl": 1} and len(fake.sent) == 1


@pytest.mark.parametrize("body", [[1, 2], "text", 7])
def test_a_reply_that_is_not_an_object_is_a_failure_not_a_crash(conn: sqlite3.Connection, body: Any) -> None:
    on(conn, "apollo", Fake(APOLLO_OK))
    fake = Fake({"/api/v1/organizations/enrich": (200, body)})
    with pytest.raises(en.Unavailable):
        en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW).company("acme.com")
    ok, detail = ig.test(conn, "acme", "apollo", transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV)
    assert not ok and detail == "apollo: AttributeError"


def test_a_cached_answer_is_used_until_it_is_30_days_old(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK))
    fake = Fake(APOLLO_OK)
    clock = [NOW]
    e = en.Enricher(conn, "acme", make_client(fake), now=lambda: clock[0])
    e.company("acme.com")
    e.company("acme.com")
    assert len(fake.sent) == 1  # paid for once
    clock[0] = NOW + timedelta(days=31)
    e.company("acme.com")
    assert len(fake.sent) == 2
    fake.routes["/api/v1/organizations/enrich"] = (200, {"organization": None})
    clock[0] = NOW + timedelta(days=62)
    assert e.company("acme.com") is None  # "not found" is cached too
    assert e.company("acme.com") is None and len(fake.sent) == 3


def test_a_failing_provider_falls_through_and_all_failing_is_unavailable(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK), priority=1)
    on(conn, "pdl", Fake({"/v5/company/enrich": (404, {})}), priority=2)
    fake = Fake({"/api/v1/organizations/enrich": (503, {}), "/v5/company/enrich": (200, {"employee_count": 12})})
    e = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW)
    assert e.company("acme.com") == {"headcount": 12, "funding_stage": "none", "sources": {"headcount": "pdl"}}
    assert e.failures == {"apollo": 1}
    fake.routes["/v5/company/enrich"] = (500, {})
    with pytest.raises(en.Unavailable):
        e.company("beta.com")
    assert e.lookup(guard.Action("enrichment", "company_lookup", "GET", "x"), "gamma.com") is None
    assert en.Enricher(conn, "other", make_client(fake)).company("acme.com") is None  # nothing on
    assert e.company("not a domain") is None


def test_the_transport_answers_build_fives_enrichment_client(conn: sqlite3.Connection) -> None:
    on(conn, "apollo", Fake(APOLLO_OK))
    fake = Fake(APOLLO_OK)
    t = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW).transport()
    url = "https://enrich.test/v1/companies?domain=acme.com"
    assert t.send(Request("GET", url, {}), 2.0).json() == {"headcount": 240, "funding_stage": "series_b"}
    fake.routes["/api/v1/organizations/enrich"] = (200, {"organization": None})
    assert t.send(Request("GET", url.replace("acme", "nobody"), {}), 2.0).json() is None
    fake.routes["/api/v1/organizations/enrich"] = (503, {})
    assert t.send(Request("GET", url.replace("acme", "down"), {}), 2.0).status == 503


def test_build_2_and_build_5_run_on_the_businesss_own_enrichment(conn: sqlite3.Connection, tmp_path: Any) -> None:
    on(conn, "apollo", Fake(APOLLO_OK))
    ds = sample_data.generate(200)
    for name, rows in ds.tables.items():
        warehouse.load(conn, name, rows)
    fake = Fake(APOLLO_OK)
    e = en.Enricher(conn, "acme", make_client(fake), now=lambda: NOW)
    tables = {t: warehouse.rows(conn, t) for t in ("accounts", "contacts", "signals", "opportunities", "touches")}
    result = outbound.build_leads(tables, e.lookup, now=sample_data.AS_OF)
    assert result.leads and all(lead.score >= outbound.QUALIFY_AT for lead in result.leads)
    assert result.counts["not_enriched"] == 0 and len(fake.sent) == result.lookups
    clock, audit, monitor = inbound.SimClock(), guard.ListAudit(), Monitor()
    clients = inbound.inbound_clients(clock, inbound.Outages(), audit=audit, monitor=monitor, crm=inbound.MockCRM())
    clients["enrichment"] = Client("enrichment", inbound.ENRICH_BASE, inbound.POLICY, transport=e.transport(),
                                   audit=audit, monitor=monitor, sleep=clock.sleep, attempts=2, timeout=2.0)  # fmt: skip
    from gtm_stack import copilot

    corpus = copilot.build_corpus(tables, [], now=sample_data.AS_OF)
    sub = {"submission_id": "s1", "channel": "form", "received_at": "2026-11-27T10:00:00Z",
           "email": "buyer@newco-0001.test", "message": "Can we get a demo?", "website": ""}  # fmt: skip
    res = inbound.process(conn, [sub], clients=clients, clock=clock, corpus=corpus,
                          model=copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED)),
                          dlq=guard.DeadLetterQueue(tmp_path / "dlq.json"), monitor=monitor,
                          allow_test_domains=True)  # fmt: skip
    assert res.counts["routed"] == 1 and res.leads[0].score == 45 + 25 + 15 and not res.leads[0].fallbacks


# --- the command line ---------------------------------------------------------------------------------------------


def test_the_command_line_runs_the_whole_lifecycle(tmp_path: Any) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()
    fake = Fake(APOLLO_OK)

    def run(*args: str) -> int:
        return cli.run(["--db", db, "--tenant", "acme", *args], transport=fake, env=ENV, say=out.append)

    assert run("enrich", "acme.com") == 1 and out[-1] == "refused: no enrichment provider is on"
    assert run("connect", "apollo", "--secret", "api_key=valuevalue") == 1 and "reference" in out[-1]
    assert run("connect", "apollo", "--secret", "api_key") == 1 and out[-1] == "refused: --secret must look like name=value"
    assert run("connect", "apollo", "--secret", "api_key=env:GTM_ACME_APOLLO_KEY", "--priority", "3") == 0
    assert run("enable", "apollo") == 1
    assert run("test", "apollo") == 0 and out[-1] == "passed: apollo: key accepted"
    assert run("enable", "apollo") == 0 and out[-1] == "apollo: on"
    out.clear()
    assert run("list") == 0
    assert any(line.startswith("enrichment apollo") and "on, test ok, priority 3" in line for line in out)
    assert any("not connected" in line and "pdl" in line for line in out)
    assert run("enrich", "acme.com") == 0 and out[-1].startswith('acme.com: {"funding_stage": "series_b"')
    fake.routes["/api/v1/organizations/enrich"] = (503, {})
    assert run("enrich", "down.com") == 0 and out[-1] == "down.com: every provider failed; try again later"
    fake.routes["/api/v1/organizations/enrich"] = (401, {})
    assert run("test", "apollo") == 1 and out[-1] == "failed: apollo: HTTP 401 (check the key)"
    assert run("disable", "apollo") == 0 and run("disconnect", "apollo") == 0
    out.clear()
    assert run("events") == 0 and [line.split()[2] for line in out] == [
        "connected", "tested", "enabled", "tested", "disabled", "disconnected"]  # fmt: skip
    assert all("GTM_ACME_APOLLO_KEY" not in line and "a-key" not in line for line in out)


@pytest.mark.parametrize("second", ["acme-eu", "acme_eu"])
def test_a_tenant_whose_secret_names_overlap_another_is_refused(conn: sqlite3.Connection, second: str) -> None:
    ig.connect(conn, "acme", "apollo", REFS["apollo"])
    prefix = ig.secret_prefix(second)
    with pytest.raises(ig.IntegrationError, match="their secret variable names overlap"):
        ig.connect(conn, second, "apollo", {"api_key": f"env:{prefix}APOLLO_KEY"})
    ig.connect(conn, "acme", "apollo", REFS["apollo"])  # the same business again is fine
    ig.connect(conn, "beta", "apollo", {"api_key": "env:GTM_BETA_APOLLO_KEY"})  # and one that doesn't overlap


def test_a_shorter_overlapping_tenant_is_refused_too(conn: sqlite3.Connection) -> None:
    ig.connect(conn, "acme-eu", "apollo", {"api_key": "env:GTM_ACME_EU_APOLLO_KEY"})
    with pytest.raises(ig.IntegrationError, match="can't be used beside 'acme-eu'"):
        ig.connect(conn, "acme", "apollo", {"api_key": "env:GTM_ACME_EU_APOLLO_KEY"})
    ig.connect(conn, "ac", "apollo", {"api_key": "env:GTM_AC_APOLLO_KEY"})  # GTM_AC_ can't name GTM_ACME_EU_*
