"""One typed client for every outside call: guard, retry, idempotency key and monitoring in one place.

The guard's `Action` is built from the request that is really sent, so what the guard checks and what goes over
the wire cannot differ. This is the only module allowed to open a network connection (a test enforces it).
"""

from __future__ import annotations

import html
import json
import time
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlencode, urlsplit

from gtm_stack import core as guard

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_BODY = 10 * 1024 * 1024
MAX_RETRY_RATE = 0.25
# Where a SOAP envelope takes the access token. The client puts it in itself, so no caller holds or hashes the token.
TOKEN_HERE = "<!--access token-->"  # nosec B105: a marker, not a secret


@dataclass(frozen=True)
class Request:
    method: str
    url: str
    headers: Mapping[str, str]
    body: bytes | None = None


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


class Transport(Protocol):
    def send(self, request: Request, timeout: float) -> Response: ...


class TransientError(Exception):
    """Worth retrying: a timeout, a dropped connection, or a transient HTTP status."""

    def __init__(self, reason: str, *, status: int = 0, retry_after: float | None = None) -> None:
        super().__init__(reason)
        self.status = status
        self.retry_after = retry_after


class CallFailed(RuntimeError):
    """`body` is the error reply, for a caller to read a vendor's error code from; it is never in the message. `tries`
    is how many times it was sent: after a retry, a refusal says nothing about whether an earlier try landed."""

    def __init__(self, system: str, operation: str, status: int, reason: str, body: bytes = b"",
                 tries: int = 1) -> None:  # fmt: skip
        super().__init__(f"{system}.{operation} failed: {reason}")
        self.tries = tries
        self.system, self.operation, self.status, self.reason, self.body = system, operation, status, reason, body


def retry_after(headers: Mapping[str, str]) -> float | None:
    """Seconds from a `Retry-After` header. The HTTP-date form is ignored (the backoff delay applies)."""
    value = {k.lower(): v for k, v in headers.items()}.get("retry-after", "")
    try:
        return max(0.0, float(value))
    except ValueError:
        return None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # a redirect could reach a host the guard never saw; it comes back as a 3xx Response


class UrllibTransport:
    """The real transport, standard library only. HTTPS only (plain HTTP to localhost, for tests)."""

    def __init__(self) -> None:
        self._open = urllib.request.build_opener(_NoRedirect).open

    def send(self, request: Request, timeout: float) -> Response:
        parts = urlsplit(request.url)
        local = parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost")
        if parts.scheme != "https" and not local:
            raise ValueError("only https URLs may be called")
        req = urllib.request.Request(request.url, data=request.body, method=request.method,
                                     headers=dict(request.headers))  # fmt: skip
        try:
            try:
                resp = self._open(req, timeout=timeout)
            except urllib.error.HTTPError as err:  # an answer all the same, with its own status
                resp = err
            with resp:
                return Response(resp.status, dict(resp.headers), _read(resp))
        except ValueError:  # an oversized answer or a malformed URL: asking again won't help
            raise
        except Exception as err:  # the network failed, or the answer was cut off part way
            raise TransientError(f"network: {type(err).__name__}") from err


def _read(stream: Any) -> bytes:
    body: bytes = stream.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise ValueError("response larger than 10 MB")
    return body


class Monitor:
    """Counts per `system.operation` and seam results. Counts and names only: no URLs, headers or payloads."""

    def __init__(self) -> None:
        self.calls: defaultdict[str, Counter[str]] = defaultdict(Counter)
        self.seams: list[tuple[str, bool]] = []
        self.counters: Counter[str] = Counter()

    def record(self, system: str, operation: str, *, attempts: int, outcome: str) -> None:
        c = self.calls[f"{system}.{operation}"]
        c["calls"] += 1
        c["attempts"] += attempts
        c[outcome] += 1

    def count(self, name: str) -> None:
        self.counters[name] += 1

    def seam(self, report: Any) -> None:
        self.seams.append((str(report.name), bool(report.passed)))

    def alerts(self, dlq_depth: int) -> list[str]:
        attempts = sum(c["attempts"] for c in self.calls.values())
        retries = attempts - sum(c["calls"] - c["refused"] for c in self.calls.values())
        fired = {
            "R1 dlq_not_empty": dlq_depth > 0,
            "R2 calls_failed": any(c["failed"] for c in self.calls.values()),
            "R3 retry_rate": attempts > 0 and retries / attempts > MAX_RETRY_RATE,
            "R4 seam_failed": any(not ok for _, ok in self.seams),
            "R5 webhooks_forged": self.counters["webhooks_forged"] > 0,
        }  # fmt: skip
        return [name for name, on in fired.items() if on]

    def report(self, dlq_depth: int) -> dict[str, Any]:
        return {"calls": {k: dict(sorted(v.items())) for k, v in sorted(self.calls.items())},
                "counters": dict(sorted(self.counters.items())),
                "seams": [{"name": n, "passed": ok} for n, ok in self.seams], "dlq_depth": dlq_depth,
                "alerts": self.alerts(dlq_depth)}  # fmt: skip


class Client:
    """Every outside call goes through `call`: guard once, then send with retries, then record the outcome."""

    def __init__(
        self,
        system: str,
        base_url: str,
        policy: guard.Policy,
        *,
        transport: Transport,
        audit: guard.AuditSink,
        monitor: Monitor,
        approve: Callable[[guard.Action], bool] | None = None,
        attempts: int = 4,
        backoff: guard.Backoff = guard.Backoff(),  # noqa: B008 (frozen, so sharing the default is safe)
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 10.0,
        headers: Mapping[str, str] | None = None,
        write_key: bool = True,
    ) -> None:
        self.write_key = write_key  # whether this API takes an Idempotency-Key: some refuse a write that has one
        self.system, self.base_url, self.policy = system, base_url.rstrip("/"), policy
        self.transport, self.audit, self.monitor, self.approve = transport, audit, monitor, approve
        self.attempts, self.backoff, self.sleep, self.timeout = attempts, backoff, sleep, timeout
        self.headers = dict(headers or {})
        # Optional, per-call copy of the client. Runs once after approval, outside the transport retry loop.
        self.before_dispatch: Callable[[], None] | None = None

    def call(
        self,
        operation: str,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
        form: Mapping[str, str] | None = None,
        xml: str | None = None,
        may_refuse: Collection[int] = (),
    ) -> Response:
        """`body` is sent as JSON; `form` (for an OAuth token endpoint) as a URL-encoded form; `xml` as a SOAP call,
        with the client's bearer token put at its first `TOKEN_HERE`. One of them at most. A status in
        `may_refuse` is an answer the caller asked about: it raises all the same, but counts as `declined`, not as
        `failed`."""
        if sum(x is not None for x in (body, form, xml)) > 1:
            raise ValueError("send a JSON body, a form or XML, not two of them")
        method = method.upper()
        url = self.base_url + path + ("?" + urlencode(params) if params else "")
        action = guard.Action(self.system, operation, method, url, tuple(sorted(body or form or {})))
        headers = dict(self.headers)
        data = None
        if body is not None:
            data = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
            headers.setdefault("Content-Type", "application/json")  # a provider may need its own JSON type
        elif form is not None:
            data = urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif xml is not None:
            token = html.escape(headers.get("Authorization", "").removeprefix("Bearer "))
            data = xml.replace(TOKEN_HERE, token, 1).encode()  # the first only: a later one came in with a value
            headers |= {"Content-Type": "text/xml; charset=utf-8", "Accept": "text/xml", "SOAPAction": '""'}
        # A read sent as POST (a search, free/busy, a sign-in) changes nothing, so it needs no idempotency key, and
        # a key made from a sign-in form would be a hash of its secrets.
        post_read = operation in self.policy.post_reads.get(self.system, ())
        if self.write_key and method not in guard.SAFE_METHODS and not post_read:
            headers["Idempotency-Key"] = guard.idempotency_key(action, body or form or {"xml": xml})
        request = Request(method, url, headers, data)
        tries = 0

        def attempt() -> Response:
            nonlocal tries
            tries += 1
            resp = self.transport.send(request, self.timeout)
            if resp.status in RETRY_STATUSES:
                raise TransientError(f"HTTP {resp.status}", status=resp.status, retry_after=retry_after(resp.headers))
            return resp

        def send(_: guard.Action) -> Response:
            if self.before_dispatch is not None:
                self.before_dispatch()
            return guard.with_retry(attempt, attempts=self.attempts, backoff=self.backoff,
                                    retry_on=(TransientError,), sleep=self.sleep)  # fmt: skip

        try:
            resp = guard.guarded(self.policy, audit=self.audit, approve=self.approve)(send)(action)
        except guard.GuardRefused:
            self.monitor.record(self.system, operation, attempts=0, outcome="refused")
            raise
        except TransientError as err:
            self.monitor.record(self.system, operation, attempts=tries, outcome="failed")
            raise CallFailed(self.system, operation, err.status, str(err), tries=tries) from err
        except Exception:  # anything else (a refused URL, an oversized body) is loud, and still counted
            self.monitor.record(self.system, operation, attempts=tries, outcome="failed")
            raise
        if not 200 <= resp.status < 300:
            self.monitor.record(self.system, operation, attempts=tries,
                                outcome="declined" if resp.status in may_refuse else "failed")  # fmt: skip
            raise CallFailed(self.system, operation, resp.status, f"HTTP {resp.status}", resp.body, tries)
        self.monitor.record(self.system, operation, attempts=tries, outcome="ok")
        return resp
