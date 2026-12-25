import http.client
import json
import re
import ssl
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import core as g
from gtm_stack.core import client as c

ROOT = Path(__file__).resolve().parents[2]
POLICY = g.Policy(reads={"crm": frozenset({"get_account"})}, writes={"crm": frozenset({"update_account"})},
                  targets={"crm.get_account": "https://crm.test/v1/accounts",
                           "crm.update_account": "https://crm.test/v1/accounts"})  # fmt: skip


class Scripted:
    """A Transport that answers from a script: a status int, a Response, or an exception to raise."""

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.sent: list[c.Request] = []

    def send(self, request: c.Request, timeout: float) -> c.Response:
        self.sent.append(request)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item if isinstance(item, c.Response) else c.Response(item, {}, b'{"ok": true}')


def make(transport: Any, **kw: Any) -> tuple[c.Client, g.ListAudit, c.Monitor, list[float]]:
    audit, monitor = g.ListAudit(), c.Monitor()
    slept: list[float] = []
    cl = c.Client("crm", "https://crm.test/", POLICY, transport=transport, audit=audit, monitor=monitor,
                  sleep=slept.append, backoff=g.Backoff(base=1, factor=2, max_delay=5), **kw)  # fmt: skip
    return cl, audit, monitor, slept


def test_read_builds_the_action_from_the_real_request_and_sends_no_key() -> None:
    t = Scripted(200)
    cl, audit, monitor, _ = make(t)
    resp = cl.call("get_account", "get", "/v1/accounts/acc-1", params={"fields": "owner"})
    assert resp.json() == {"ok": True}
    (req,) = t.sent
    assert (req.method, req.url, req.body) == ("GET", "https://crm.test/v1/accounts/acc-1?fields=owner", None)
    assert "Idempotency-Key" not in req.headers
    assert audit.records[0]["target"] == "https://crm.test/v1/accounts/acc-1"
    assert (audit.records[0]["decision"], audit.records[0]["rule_id"]) == ("allow", "GG5")
    assert monitor.calls["crm.get_account"] == {"calls": 1, "attempts": 1, "ok": 1}


def test_a_call_off_its_declared_target_is_refused_and_never_sent() -> None:
    t = Scripted()
    cl, audit, monitor, _ = make(t)
    with pytest.raises(g.GuardRefused) as err:
        cl.call("get_account", "GET", "/v1/export")
    assert err.value.result.rule_id == "GG7"
    assert t.sent == [] and audit.records[0]["rule_id"] == "GG7"
    assert monitor.calls["crm.get_account"] == {"calls": 1, "attempts": 0, "refused": 1}


def test_write_needs_a_yes_and_keeps_one_idempotency_key_across_retries() -> None:
    t = Scripted()
    cl, _, monitor, _ = make(t)
    with pytest.raises(g.GuardRefused) as err:
        cl.call("update_account", "PATCH", "/v1/accounts/acc-1", body={"owner_id": "rep-01"})
    assert err.value.result.rule_id == "GG6"
    assert t.sent == [] and monitor.calls["crm.update_account"]["refused"] == 1

    t = Scripted(503, 200)
    cl, audit, _, _ = make(t, approve=lambda action: action.target.endswith("acc-1"))
    cl.call("update_account", "PATCH", "/v1/accounts/acc-1", body={"owner_id": "rep-01", "a": 1})
    first, second = t.sent
    assert first == second and first.body == b'{"a":1,"owner_id":"rep-01"}'
    assert first.headers["Content-Type"] == "application/json"
    action = g.Action("crm", "update_account", "PATCH", "https://crm.test/v1/accounts/acc-1", ("a", "owner_id"))
    assert first.headers["Idempotency-Key"] == g.idempotency_key(action, {"owner_id": "rep-01", "a": 1})
    assert audit.records[0]["decision"] == "allow"


def test_an_api_that_refuses_the_key_never_gets_one() -> None:
    t = Scripted(503, 200)
    cl, _, _, _ = make(t, approve=lambda action: True, write_key=False)
    cl.call("update_account", "PATCH", "/v1/accounts/acc-1", body={"a": 1})
    assert len(t.sent) == 2 and not any("Idempotency-Key" in r.headers for r in t.sent)


@pytest.mark.parametrize("status", sorted(c.RETRY_STATUSES))
def test_each_transient_status_is_retried(status: int) -> None:
    cl, _, monitor, slept = make(Scripted(status, 200))
    assert cl.call("get_account", "GET", "/v1/accounts").status == 200
    assert slept == [1.0] and monitor.calls["crm.get_account"]["attempts"] == 2


def test_timeouts_retry_with_backoff_and_retry_after_is_honoured() -> None:
    later = c.Response(429, {"retry-after": "3"}, b"")
    cl, _, _, slept = make(Scripted(c.TransientError("network: timeout"), later, 200))
    cl.call("get_account", "GET", "/v1/accounts")
    assert slept == [1.0, 3.0]  # attempt 1 waits 2 s by backoff, but the server asked for 3


def test_retry_after_beyond_the_cap_fails_at_once() -> None:
    cl, _, monitor, slept = make(Scripted(c.Response(429, {"Retry-After": "60"}, b""), 200))
    with pytest.raises(c.CallFailed) as err:
        cl.call("get_account", "GET", "/v1/accounts")
    assert (err.value.status, err.value.reason) == (429, "HTTP 429") and slept == []
    assert monitor.calls["crm.get_account"] == {"calls": 1, "attempts": 1, "failed": 1}


@pytest.mark.parametrize("status", [302, 400, 404])
def test_permanent_statuses_and_redirects_fail_without_a_retry(status: int) -> None:
    t = Scripted(status, 200)
    cl, _, _, _ = make(t)
    with pytest.raises(c.CallFailed) as err:
        cl.call("get_account", "GET", "/v1/accounts")
    assert err.value.status == status and str(err.value) == f"crm.get_account failed: HTTP {status}"
    assert len(t.sent) == 1


def test_exhausted_retries_raise_call_failed_with_the_last_cause() -> None:
    cl, _, monitor, _ = make(Scripted(503, 503, 503, 503))
    with pytest.raises(c.CallFailed) as err:
        cl.call("get_account", "GET", "/v1/accounts")
    assert (err.value.status, err.value.reason) == (503, "HTTP 503")
    assert monitor.calls["crm.get_account"] == {"calls": 1, "attempts": 4, "failed": 1}
    cl, _, _, _ = make(Scripted(*[c.TransientError("network: timeout")] * 4))
    with pytest.raises(c.CallFailed) as err:
        cl.call("get_account", "GET", "/v1/accounts")
    assert (err.value.status, err.value.reason) == (0, "network: timeout")


def test_an_unexpected_transport_error_is_counted_and_raised() -> None:
    cl, _, monitor, _ = make(Scripted(ValueError("only https URLs may be called")))
    with pytest.raises(ValueError):
        cl.call("get_account", "GET", "/v1/accounts")
    assert monitor.calls["crm.get_account"]["failed"] == 1


def test_no_secret_reaches_the_audit_or_the_monitor() -> None:
    cl, audit, monitor, _ = make(Scripted(200), headers={"Authorization": "Bearer sk-live-123"})
    cl.call("get_account", "GET", "/v1/accounts", params={"api_key": "sk-live-456"})
    dumped = json.dumps([audit.records, monitor.report(0)])
    assert "sk-live" not in dumped and "Authorization" not in dumped and "api_key" not in dumped


def test_retry_after_parsing() -> None:
    assert c.retry_after({"Retry-After": "2.5"}) == 2.5
    assert c.retry_after({"retry-after": "-5"}) == 0.0
    assert c.retry_after({"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}) is None
    assert c.retry_after({}) is None


def test_monitor_alerts_fire_one_rule_at_a_time() -> None:
    m = c.Monitor()
    assert m.alerts(0) == [] and m.report(0)["alerts"] == []
    assert m.alerts(1) == ["R1 dlq_not_empty"]
    m.record("s", "o", attempts=1, outcome="failed")
    assert m.alerts(0) == ["R2 calls_failed"]
    m = c.Monitor()
    m.record("s", "o", attempts=2, outcome="ok")
    assert m.alerts(0) == ["R3 retry_rate"]  # 1 retry in 2 attempts
    m.record("s", "o", attempts=0, outcome="refused")
    for _ in range(3):
        m.record("s", "o", attempts=1, outcome="ok")
    assert m.alerts(0) == []  # 1 in 5, and a refusal is not a retry
    m.seam(type("Report", (), {"name": "x", "passed": False})())
    assert m.alerts(0) == ["R4 seam_failed"]
    m = c.Monitor()
    m.count("webhooks_forged")
    assert m.alerts(0) == ["R5 webhooks_forged"]
    assert m.report(0)["counters"] == {"webhooks_forged": 1}


# The real transport, against a local server.


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "https://elsewhere.test/")
            self.end_headers()
            return
        status, body = {"/ok": (200, b"hello"), "/err": (500, b"broken"), "/big": (200, b"x" * 64)}[self.path]
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def server() -> Iterator[str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_urllib_transport_returns_statuses_and_refuses_redirects(server: str, monkeypatch: pytest.MonkeyPatch) -> None:
    t = c.UrllibTransport()
    ok = t.send(c.Request("GET", server + "/ok", {}), 5)
    assert (ok.status, ok.body) == (200, b"hello")
    err = t.send(c.Request("GET", server + "/err", {}), 5)
    assert (err.status, err.body) == (500, b"broken")
    assert t.send(c.Request("GET", server + "/redirect", {}), 5).status == 302
    monkeypatch.setattr(c, "MAX_BODY", 10)
    with pytest.raises(ValueError, match="10 MB"):
        t.send(c.Request("GET", server + "/big", {}), 5)


def test_urllib_transport_refuses_plain_urls_and_maps_network_errors() -> None:
    t = c.UrllibTransport()
    for url in ("http://example.test/", "ftp://127.0.0.1/", "file:///etc/hosts"):
        with pytest.raises(ValueError, match="https"):
            t.send(c.Request("GET", url, {}), 1)
    with pytest.raises(c.TransientError, match="network"):
        t.send(c.Request("GET", "http://127.0.0.1:9/", {}), 1)  # port 9 (discard) is closed


@pytest.mark.parametrize("error", [http.client.IncompleteRead(b"half"), ssl.SSLError("bad record"), OSError("reset")])
def test_an_answer_cut_off_part_way_is_a_network_error(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    """It must not escape as a traceback: after a write, the caller has to record that nobody knows if it landed."""
    def cut(*args: object, **kwargs: object) -> None:
        raise error

    t = c.UrllibTransport()
    monkeypatch.setattr(t, "_open", cut)
    with pytest.raises(c.TransientError, match=type(error).__name__):
        t.send(c.Request("POST", "https://api.example.test/", {}), 1)


NETWORK = re.compile(r"^\s*(import|from)\s+(urllib\.request|urllib\s+import\s+request|http\.client|socket|ssl|smtplib|"
                     r"ftplib|requests|httpx|aiohttp)\b", re.M)  # fmt: skip


def test_only_the_client_opens_network_connections() -> None:
    offenders = [p.relative_to(ROOT).as_posix() for d in ("src", "scripts")
                 for p in (ROOT / d).rglob("*.py") if NETWORK.search(p.read_text(encoding="utf-8"))]  # fmt: skip
    assert offenders == ["src/gtm_stack/core/client.py"]
    assert NETWORK.search("from urllib import request\n") and NETWORK.search("import socket\n")
