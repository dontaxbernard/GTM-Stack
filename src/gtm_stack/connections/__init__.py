"""Bring-your-own integrations: each business connects its own outside accounts, tests them, and turns them on.

One lifecycle for every kind (enrichment, calendar, email, AI model):

    connect     store the provider and references to its secrets ("env:GTM_ACME_APOLLO_KEY"), disabled
    test        one harmless read with the business's own credentials; records ok or failed
    enable      only after a passing test (and any extra gate the kind adds, such as evals for a model)
    disable     stop using it; nothing is deleted
    disconnect  the offboarding step: disable, forget the references and drop cached answers

A key is never stored, logged or printed: the warehouse holds only where to find it, and it is read at call time.
Every step is written to `integration_events`. Each provider's calls go through `core.client.Client`, so
reads are on an allow-list, writes wait for a person's yes, and everything is retried, audited and monitored.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client, Monitor, Transport

KINDS = ("enrichment", "calendar", "email", "llm", "crm_write")
SECRET_REF = re.compile(r"env:[A-Z][A-Z0-9_]{1,63}")


def secret_prefix(tenant: str) -> str:
    """Every environment variable a business's references name starts with this, so one business can never point
    at another's key (or at the host's own settings): tenant "acme-eu" -> "GTM_ACME_EU_"."""
    return "GTM_" + tenant.upper().replace("-", "_") + "_"


NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


class IntegrationError(RuntimeError):
    """A step was refused. The message names the provider and the reason, never a secret's value."""


@dataclass(frozen=True)
class OAuth:
    """A provider signed in with OAuth: the business's own app (client id and secret) and a refresh token from its
    one-time consent. A short-lived access token is fetched with them when a run starts and kept only in memory.
    `token_url` may name a setting in braces, such as Microsoft's `{tenant_id}`. With `grant` "client_credentials" the
    app signs in as itself and there is no refresh token."""

    token_url: str
    scope: str = ""
    grant: str = "refresh_token"

    @property
    def needs(self) -> tuple[str, ...]:
        return APP_NEEDS if self.grant == "client_credentials" else OAUTH_NEEDS


@dataclass(frozen=True)
class Provider:
    """What a provider needs and how to call it. `headers` builds the auth headers from the resolved secrets."""

    name: str
    kind: str
    title: str
    base_url: str
    needs: tuple[str, ...]  # names of the secret values this provider needs, such as ("api_key",)
    reads: Mapping[str, str]  # operation -> URL path prefix; `{name}` is filled from the connection's settings
    # One harmless read (client, secrets, settings) -> detail; raises on failure.
    test: Callable[[Client, Mapping[str, str], Mapping[str, str]], str]
    headers: Callable[[Mapping[str, str]], Mapping[str, str]]
    writes: Mapping[str, str] = field(default_factory=dict)
    post_reads: frozenset[str] = frozenset()  # reads the API only accepts as POST
    settings: tuple[str, ...] = ()  # non-secret settings the provider needs, such as a calendar id
    test_cost: str = "free"  # what the test call costs the business, shown before it runs
    paid: bool = False  # each lookup costs the business a credit: never retried, and capped per day
    # The business gives its own endpoint (settings["base_url"], https only), as for a self-hosted model.
    custom_endpoint: bool = False
    oauth: OAuth | None = None  # signs in with `oauth.needs`; headers get "access_token"
    or_needs: tuple[str, ...] = ()  # another set of secrets it takes in place of `needs`
    check_settings: Callable[[Mapping[str, str]], None] | None = None  # raises IntegrationError on bad settings

    timeout: float = 10.0  # seconds per call; a model writing an answer needs longer
    write_key: bool = True  # False for an API that refuses an Idempotency-Key; its writes must be safe to repeat
    base_for: Callable[[Mapping[str, str]], str] | None = None  # the API address from settings (Mailgun's region)

    def policy(self, base_url: str | None = None, settings: Mapping[str, str] | None = None) -> guard.Policy:
        """Each operation may reach only its own path. A path naming a setting (Mailgun's `{domain}`) is filled
        from the connection's settings, which `check_settings` has already validated."""
        base = (base_url or self.base_url).rstrip("/")
        ops = {op: path if settings is None else path.format_map(settings)
               for op, path in {**self.reads, **self.writes}.items()}  # fmt: skip
        return guard.Policy(reads={self.name: frozenset(self.reads)}, writes={self.name: frozenset(self.writes)},
                            targets={f"{self.name}.{op}": base + path for op, path in ops.items()},
                            post_reads={self.name: self.post_reads})  # fmt: skip

    def __post_init__(self) -> None:
        # Read-only views: frozen=True only stops rebinding a field, not `provider.writes["x"] = ...`.
        for name in ("reads", "writes"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
        object.__setattr__(self, "post_reads", frozenset(self.post_reads))


REGISTRY: dict[str, Provider] = {}
APP_NEEDS = ("client_id", "client_secret")
OAUTH_NEEDS = (*APP_NEEDS, "refresh_token")


def register(provider: Provider) -> Provider:
    if provider.kind not in KINDS or not NAME.fullmatch(provider.name) or provider.name in REGISTRY:
        raise ValueError(f"bad or duplicate provider {provider.name!r}")
    if (oauth := provider.oauth) and not any(set(oauth.needs) <= set(n) for n in (provider.needs, provider.or_needs)):
        raise ValueError(f"{provider.name}: an OAuth provider needs {', '.join(oauth.needs)}")
    REGISTRY[provider.name] = provider
    return provider


def needed(p: Provider) -> str:
    """The secrets a provider needs, in words."""
    return " or ".join(", ".join(n) for n in (p.needs, p.or_needs) if n) or "none"


def provider(name: str) -> Provider:
    try:
        return REGISTRY[name]
    except KeyError:
        raise IntegrationError(f"unknown provider {name!r}") from None


@dataclass(frozen=True)
class Connection:
    tenant: str
    provider: Provider
    secret_refs: Mapping[str, str]
    settings: Mapping[str, str]
    priority: int
    enabled: bool
    status: str


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def log_event(conn: sqlite3.Connection, tenant: str, name: str, event: str, detail: str = "") -> None:
    """Add a row to `integration_events`. The detail is a fixed shape with names and counts, never a value."""
    _event(conn, tenant, name, event, detail)


def _event(conn: sqlite3.Connection, tenant: str, name: str, event: str, detail: str = "") -> None:
    # The id sorts in the order events happened (nanosecond clock first), on SQLite and Postgres alike.
    event_id = f"{time.time_ns():020d}-{uuid.uuid4().hex[:8]}"
    conn.execute("INSERT INTO integration_events (event_id, at, tenant, provider, event, detail) VALUES "
                 "(?, ?, ?, ?, ?, ?)", (event_id, _now(), tenant, name, event, detail))  # fmt: skip


def _tenant(tenant: str) -> str:
    if not NAME.fullmatch(tenant):
        raise IntegrationError("bad tenant id")
    return tenant


def connect(conn: sqlite3.Connection, tenant: str, name: str, secret_refs: Mapping[str, str], *,
            settings: Mapping[str, str] | None = None, priority: int = 100) -> Connection:  # fmt: skip
    """Store (or replace) a provider for this business, disabled and untested. Refs must be `env:NAME`. Connecting
    again with the same references and settings only changes the priority."""
    p, tenant, settings = provider(name), _tenant(tenant), dict(settings or {})
    if set(secret_refs) not in (set(p.needs), set(p.or_needs or p.needs)):
        raise IntegrationError(f"{name}: needs secrets {needed(p)}")
    prefix = secret_prefix(tenant)
    if bad := [k for k, ref in secret_refs.items() if not SECRET_REF.fullmatch(ref)]:
        raise IntegrationError(f"{name}: {', '.join(sorted(bad))} must be a reference like env:{prefix}KEY, "
                               "not a value")  # fmt: skip
    if bad := [k for k, ref in secret_refs.items() if not ref.removeprefix("env:").startswith(prefix)]:
        raise IntegrationError(f"{name}: {', '.join(sorted(bad))} must name a variable starting {prefix}")
    # "acme" and "acme-eu" (or "acme_eu") have overlapping prefixes, so one could name the other's variables: on one
    # machine, a business whose prefix overlaps another's is refused.
    others = {r[0] for r in conn.execute("SELECT DISTINCT tenant FROM integrations WHERE tenant != ?", (tenant,))}
    if clash := sorted(t for t in others if secret_prefix(t).startswith(prefix) or prefix.startswith(secret_prefix(t))):
        raise IntegrationError(f"tenant {tenant!r} can't be used beside {clash[0]!r} on this machine: their secret "
                               f"variable names overlap ({prefix}, {secret_prefix(clash[0])}); pick another tenant id")
    allowed = set(p.settings) | ({"base_url"} if p.custom_endpoint else set()) | ({"daily_limit"} if p.paid else set())
    if set(settings) - allowed or not all(isinstance(v, str) for v in settings.values()):
        raise IntegrationError(f"{name}: settings must be text, from {', '.join(sorted(allowed)) or 'none'}")
    if p.custom_endpoint:
        url = urlsplit(settings.get("base_url", ""))
        # Plain http only to this machine itself (a model served next to GTM Stack): nothing crosses a network.
        local = url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")
        if (url.scheme != "https" and not local) or not url.hostname or url.query or url.fragment or url.username:
            raise IntegrationError(f"{name}: base_url must be an https address (or http://localhost) with no query "
                                   "or login")  # fmt: skip
    if p.check_settings is not None:
        try:
            p.check_settings(settings)
        except IntegrationError as err:
            raise IntegrationError(f"{name}: {err}") from None
    limit = settings.get("daily_limit", "0")
    if not (limit.isascii() and limit.isdigit() and int(limit) <= 100_000):
        raise IntegrationError(f"{name}: daily_limit must be a whole number from 0 to 100000")
    if not 0 <= priority <= 1000:
        raise IntegrationError(f"{name}: priority must be 0 to 1000")
    refs, text = json.dumps(dict(secret_refs), sort_keys=True), json.dumps(settings, sort_keys=True)
    old = conn.execute("SELECT secret_refs, settings FROM integrations WHERE tenant = ? AND provider = ?",
                       (tenant, name)).fetchone()  # fmt: skip
    if old is not None and (old["secret_refs"], old["settings"]) == (refs, text):
        # Same credentials and settings: keep the test result and on/off state (a re-test can cost a credit).
        with conn:
            conn.execute("UPDATE integrations SET priority = ? WHERE tenant = ? AND provider = ?",
                         (priority, tenant, name))  # fmt: skip
            _event(conn, tenant, name, "priority set", str(priority))
        return get(conn, tenant, name)
    with conn:
        conn.execute("DELETE FROM integrations WHERE tenant = ? AND provider = ?", (tenant, name))
        conn.execute("INSERT INTO integrations (tenant, provider, kind, secret_refs, settings, priority) VALUES "
                     "(?, ?, ?, ?, ?, ?)", (tenant, name, p.kind, refs, text, priority))  # fmt: skip
        _event(conn, tenant, name, "connected")
    return get(conn, tenant, name)


def get(conn: sqlite3.Connection, tenant: str, name: str) -> Connection:
    row = conn.execute("SELECT * FROM integrations WHERE tenant = ? AND provider = ?", (tenant, name)).fetchone()
    if row is None:
        raise IntegrationError(f"{name} is not connected")
    return Connection(tenant, provider(name), json.loads(row["secret_refs"]), json.loads(row["settings"]),
                      row["priority"], bool(row["enabled"]), row["status"])  # fmt: skip


def connections(conn: sqlite3.Connection, tenant: str, kind: str | None = None, *,
                enabled_only: bool = False) -> list[Connection]:  # fmt: skip
    """This business's providers, best priority first (then by name). Rows of other kinds are skipped before their
    provider is looked up, so a command that never loads a kind (CRM write-back) still works beside it."""
    rows = conn.execute("SELECT provider, kind FROM integrations WHERE tenant = ? ORDER BY priority, provider",
                        (tenant,))  # fmt: skip
    out = [get(conn, tenant, r["provider"]) for r in rows.fetchall() if kind is None or r["kind"] == kind]
    return [c for c in out if c.enabled or not enabled_only]


def secrets(c: Connection, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The secret values, read now from the environment. A missing or empty one is an error naming the reference."""
    env = os.environ if env is None else env
    out = {}
    for key, ref in c.secret_refs.items():
        value = env.get(ref.removeprefix("env:"), "")
        if not value.strip():
            raise IntegrationError(f"{c.provider.name}: {ref} is not set")
        out[key] = value
    return out


def client(c: Connection, *, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
           approve: Callable[[guard.Action], bool] | None = None, env: Mapping[str, str] | None = None,
           sleep: Callable[[float], None] = time.sleep, attempts: int = 3,
           timeout: float | None = None) -> Client:  # fmt: skip
    """A guarded Client for this connection, with the business's own credentials in its headers. For an OAuth
    provider this first fetches an access token, which lasts about an hour: build clients per run."""
    values, timeout = secrets(c, env), c.provider.timeout if timeout is None else timeout
    if c.provider.oauth is not None and set(c.provider.oauth.needs) <= set(values):
        values["access_token"] = access_token(c, c.provider.oauth, values, transport=transport, audit=audit,
                                              monitor=monitor, sleep=sleep, timeout=timeout)  # fmt: skip
    headers = {"Accept": "application/json", **c.provider.headers(values)}
    base = base_url(c)
    # A paid lookup is sent once: a timed-out call the provider did serve would be billed again on a retry.
    return Client(c.provider.name, base, c.provider.policy(base, c.settings), transport=transport, audit=audit,
                  monitor=monitor, approve=approve, attempts=1 if c.provider.paid else attempts, sleep=sleep,
                  timeout=timeout, headers=headers, write_key=c.provider.write_key)  # fmt: skip


def token_url(c: Connection, oauth: OAuth) -> str:
    url = oauth.token_url
    for key, value in c.settings.items():
        url = url.replace("{" + key + "}", value.strip().rstrip("/"))
    parts = urlsplit(url)
    if "{" in url or parts.scheme != "https" or not parts.hostname:
        raise IntegrationError(f"{c.provider.name}: a setting the sign-in address needs is missing")
    return url


def access_token(c: Connection, oauth: OAuth, values: Mapping[str, str], *, transport: Transport,
                 audit: guard.AuditSink, monitor: Monitor, sleep: Callable[[float], None] = time.sleep,
                 timeout: float = 10.0) -> str:  # fmt: skip
    """Trade the business's refresh token (or its app's own id and secret) for an access token at the provider's
    sign-in endpoint (a read: it changes nothing, and the token is never stored or logged)."""
    url = token_url(c, oauth)
    parts = urlsplit(url)
    origin, system = f"{parts.scheme}://{parts.netloc}", f"{c.provider.name}-signin"
    policy = guard.Policy(reads={system: frozenset({"token"})}, targets={f"{system}.token": url},
                          post_reads={system: frozenset({"token"})})  # fmt: skip
    form = {"grant_type": oauth.grant, **{name: values[name] for name in oauth.needs}}
    if oauth.scope:
        form["scope"] = oauth.scope
    signin = Client(system, origin, policy, transport=transport, audit=audit, monitor=monitor, attempts=2,
                    sleep=sleep, timeout=timeout, headers={"Accept": "application/json"})  # fmt: skip
    try:
        body = signin.call("token", "POST", parts.path, form=form).json()
    except CallFailed as err:
        why = ("sign in again: the refresh token was revoked or expired" if "refresh_token" in oauth.needs else
               "the client id or secret was refused, or the client-credentials flow is off")  # fmt: skip
        hint = f" ({why})" if err.status in (400, 401) else ""
        raise IntegrationError(f"{c.provider.name}: sign-in failed, HTTP {err.status}{hint}") from None
    except ValueError:  # a 200 that is not JSON (a proxy's page): a failed sign-in, so callers fall back as for one
        raise IntegrationError(f"{c.provider.name}: sign-in reply was not JSON") from None
    token = body.get("access_token") if isinstance(body, Mapping) else None
    if not isinstance(token, str) or not token:
        raise IntegrationError(f"{c.provider.name}: sign-in gave no access token")
    return token


def base_url(c: Connection) -> str:
    if c.provider.base_for is not None:
        return c.provider.base_for(c.settings)
    return c.settings.get("base_url", c.provider.base_url) if c.provider.custom_endpoint else c.provider.base_url


def test(conn: sqlite3.Connection, tenant: str, name: str, *, transport: Transport, audit: guard.AuditSink,
         monitor: Monitor, env: Mapping[str, str] | None = None,
         sleep: Callable[[float], None] = time.sleep) -> tuple[bool, str]:  # fmt: skip
    """Run the provider's harmless read. Records ok or failed; a failed test also disables the provider."""
    c = get(conn, tenant, name)
    try:
        values = secrets(c, env)
        detail, ok = c.provider.test(client(c, transport=transport, audit=audit, monitor=monitor, env=env,
                                            sleep=sleep), values, c.settings), True  # fmt: skip
    except IntegrationError as err:
        detail, ok = str(err), False
    except CallFailed as err:
        detail, ok = f"{name}: HTTP {err.status}" + (" (check the key)" if err.status in (401, 403) else ""), False
    except (guard.GuardRefused, ValueError, KeyError, TypeError, AttributeError, OSError) as err:
        detail, ok = f"{name}: {type(err).__name__}", False  # the reply is never echoed: it may hold data
    with conn:
        conn.execute("UPDATE integrations SET status = ?, tested_at = ?, detail = ?, enabled = enabled * ? WHERE "
                     "tenant = ? AND provider = ?", ("ok" if ok else "failed", _now(), detail[:200], int(ok),
                                                     tenant, name))  # fmt: skip
        _event(conn, tenant, name, "tested", "ok" if ok else "failed")
    return ok, detail


# Extra conditions a kind adds before it can be enabled (the copilot's evals for a model), by kind.
ENABLE_GATES: dict[str, Callable[[sqlite3.Connection, Connection], str | None]] = {}


def enable(conn: sqlite3.Connection, tenant: str, name: str) -> Connection:
    c = get(conn, tenant, name)
    if c.status != "ok":
        raise IntegrationError(f"{name}: run a passing test before turning it on")
    gate = ENABLE_GATES.get(c.provider.kind)
    if gate is not None and (reason := gate(conn, c)) is not None:
        raise IntegrationError(f"{name}: {reason}")
    with conn:
        conn.execute("UPDATE integrations SET enabled = 1 WHERE tenant = ? AND provider = ?", (tenant, name))
        _event(conn, tenant, name, "enabled")
    return get(conn, tenant, name)


def disable(conn: sqlite3.Connection, tenant: str, name: str) -> Connection:
    get(conn, tenant, name)
    with conn:
        conn.execute("UPDATE integrations SET enabled = 0 WHERE tenant = ? AND provider = ?", (tenant, name))
        _event(conn, tenant, name, "disabled")
    return get(conn, tenant, name)


def disconnect(conn: sqlite3.Connection, tenant: str, name: str) -> None:
    """Offboarding: turn it off, forget the secret references and drop its cached answers. The key itself lives
    with the business (its environment or vault) and is revoked there, at the provider."""
    get(conn, tenant, name)
    with conn:
        conn.execute("DELETE FROM enrichment_cache WHERE tenant = ? AND provider = ?", (tenant, name))
        conn.execute("DELETE FROM llm_evals WHERE tenant = ? AND provider = ?", (tenant, name))
        conn.execute("DELETE FROM llm_usage WHERE tenant = ? AND provider = ?", (tenant, name))
        # The send log and do-not-email list stay: they are the business's record of consent and opt-outs.
        conn.execute("DELETE FROM integrations WHERE tenant = ? AND provider = ?", (tenant, name))
        _event(conn, tenant, name, "disconnected", "references, cached answers and eval results deleted")


def events(conn: sqlite3.Connection, tenant: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT at, provider, event, detail FROM integration_events WHERE "
                                          "tenant = ? ORDER BY event_id", (tenant,))]  # fmt: skip
