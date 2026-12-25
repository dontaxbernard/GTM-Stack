"""Fail-closed decisions for calls to outside systems.

The same decision pattern as the GTM Engine's guard (deny beats ask beats allow, fail closed, audit every
decision), rebuilt for API calls instead of assistant tool calls. No engine code is imported or copied.

Rules, checked in order:
  GG1  the call is malformed (empty field, unknown method)                -> deny
  GG2  the system is not in the policy                                    -> deny
  GG3  the operation is neither a declared read nor a declared write      -> deny
  GG7  the policy declares targets, and the URL is not this operation's   -> deny
  GG4  a declared read sent with a method that can change data            -> deny
  GG8  a declared read the API only takes as POST (search, free/busy)     -> allow
  GG5  a declared read                                                    -> allow
  GG6  a declared write                                                   -> ask a person
  GG0  anything goes wrong inside the guard                               -> deny
The audit log records who/what/decision only: never payload values, query strings or secrets.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Any, ParamSpec, Protocol, TypeVar
from urllib.parse import unquote, urlsplit

P = ParamSpec("P")
T = TypeVar("T")
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
SAFE_METHODS = frozenset({"GET", "HEAD"})


class Decision(Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class Action:
    system: str
    operation: str
    method: str
    target: str
    payload_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class Policy:
    """Per system: the operations that only read, and the ones that write."""

    reads: Mapping[str, frozenset[str]]
    writes: Mapping[str, frozenset[str]] = field(default_factory=dict)
    # "system.operation" -> URL prefix, or with a `*` the whole path. When any is declared, every call must match its
    # operation's own.
    targets: Mapping[str, str] = field(default_factory=dict)
    # Reads (each also in `reads`) that the outside API only accepts as POST, such as a search or free/busy query.
    post_reads: Mapping[str, frozenset[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Read-only views: frozen=True only stops rebinding a field, not `policy.writes["crm"] = ...`.
        for name in ("reads", "writes", "post_reads"):
            ops = {system: frozenset(found) for system, found in getattr(self, name).items()}
            object.__setattr__(self, name, MappingProxyType(ops))
        object.__setattr__(self, "targets", MappingProxyType(dict(self.targets)))


@dataclass(frozen=True)
class GuardDecision:
    decision: Decision
    rule_id: str
    reason: str


class GuardRefused(PermissionError):
    def __init__(self, result: GuardDecision) -> None:
        super().__init__(f"{result.rule_id}: {result.reason}")
        self.result = result


class AuditSink(Protocol):
    def write(self, record: Mapping[str, str]) -> None: ...


class ListAudit:
    def __init__(self) -> None:
        self.records: list[Mapping[str, str]] = []

    def write(self, record: Mapping[str, str]) -> None:
        self.records.append(dict(record))


def _on_target(url: str, prefix: str) -> bool:
    got, want = urlsplit(url), urlsplit(prefix)
    # Decoded first: a server reads "%2e%2e" as "..", so an encoded step up is refused like a plain one.
    if ".." in unquote(got.path).split("/") or (got.scheme, got.netloc) != (want.scheme, want.netloc):
        return False
    base = want.path.rstrip("/")
    if "*" in base:  # each * is one plain name, and nothing may follow: a read's path can't end in another call's
        return re.fullmatch(re.escape(base).replace(r"\*", "[A-Za-z0-9_-]+"), got.path) is not None
    return got.path == base or got.path.startswith(base + "/")


def _decide(action: Action, policy: Policy) -> GuardDecision:
    if not all((action.system, action.operation, action.target)) or action.method.upper() not in METHODS:
        return GuardDecision(Decision.DENY, "GG1", "malformed call")
    if action.system not in policy.reads and action.system not in policy.writes:
        return GuardDecision(Decision.DENY, "GG2", f"unknown system {action.system}")
    reads = policy.reads.get(action.system, frozenset())
    writes = policy.writes.get(action.system, frozenset())
    if action.operation not in reads and action.operation not in writes:
        return GuardDecision(Decision.DENY, "GG3", f"undeclared operation {action.operation}")
    if policy.targets:
        prefix = policy.targets.get(f"{action.system}.{action.operation}")
        if prefix is None or not _on_target(action.target, prefix):
            return GuardDecision(Decision.DENY, "GG7", f"target not declared for {action.operation}")
    if action.operation in reads:
        if action.method.upper() == "POST" and action.operation in policy.post_reads.get(action.system, ()):
            return GuardDecision(Decision.ALLOW, "GG8", "declared read the API takes as POST")
        if action.method.upper() not in SAFE_METHODS:
            return GuardDecision(Decision.DENY, "GG4", f"read {action.operation} sent as {action.method.upper()}")
        return GuardDecision(Decision.ALLOW, "GG5", "declared read")
    return GuardDecision(Decision.ASK, "GG6", f"write {action.operation} needs a person's yes")


def decide(action: Action, policy: Policy) -> GuardDecision:
    try:
        return _decide(action, policy)
    except Exception as exc:  # fail closed on anything, including bad types in the call or policy
        return GuardDecision(Decision.DENY, "GG0", f"guard error: {type(exc).__name__}")


OUTCOMES = frozenset({"allowed", "denied", "not_approved", "approver_error"})


def outcome_of(record: Mapping[str, str]) -> str:
    """A record's outcome. Records written before the field existed have none: they read as "unknown", never as
    allowed, so an old log can't be mistaken for an approval."""
    value = record.get("outcome")
    return value if value in OUTCOMES else "unknown"


def audit_record(action: Action, result: GuardDecision, outcome: str | None = None) -> dict[str, str]:
    try:
        parts = urlsplit(str(action.target))
        target = f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}{parts.path}" if parts.scheme else parts.path
    except ValueError:
        target = "<unparsable>"
    return {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "system": str(action.system),
            "operation": str(action.operation), "method": str(action.method), "target": target,
            "decision": result.decision.value, "rule_id": result.rule_id,
            "outcome": outcome or ("allowed" if result.decision is Decision.ALLOW else "denied")}  # fmt: skip


def guarded(
    policy: Policy, *, audit: AuditSink, approve: Callable[[Action], bool] | None = None
) -> Callable[[Callable[P, T]], Callable[P, T]]:
    """Wrap a client call whose first argument is its `Action`. A write runs only if `approve` says yes;
    with no approver, writes are refused. Every decision, refusals included, is audited."""
    # The guard trusts the declared Action; `core.client.Client` builds it from the real request.

    def wrap(fn: Callable[P, T]) -> Callable[P, T]:
        def inner(*args: P.args, **kwargs: P.kwargs) -> T:
            action = args[0] if args else None
            if not isinstance(action, Action):
                result = GuardDecision(Decision.DENY, "GG1", "call has no Action")
                audit.write(audit_record(Action("?", "?", "?", "?"), result))
                raise GuardRefused(result)
            result = decide(action, policy)
            outcome = None
            if result.decision is Decision.ASK:
                try:
                    yes = approve is not None and approve(action) is True
                    reason, outcome = ("approved by a person", "allowed") if yes else ("not approved", "not_approved")
                except Exception as exc:  # a broken approval step is a no, and is audited as its own outcome
                    yes, reason, outcome = False, f"approval error: {type(exc).__name__}", "approver_error"
                result = GuardDecision(Decision.ALLOW if yes else Decision.DENY, result.rule_id, reason)
            audit.write(audit_record(action, result, outcome))
            if result.decision is not Decision.ALLOW:
                raise GuardRefused(result)
            return fn(*args, **kwargs)

        return inner

    return wrap


def approver(operations: Iterable[str], budget: int) -> Callable[[Action], bool]:
    """The person's yes for one run: only these operations, at most `budget` calls."""
    ops, left = frozenset(operations), [budget]

    def approve(action: Action) -> bool:
        if action.operation not in ops or left[0] <= 0:
            return False
        left[0] -= 1
        return True

    return approve


@dataclass(frozen=True)
class Backoff:
    base: float = 0.5
    factor: float = 2.0
    max_delay: float = 30.0

    def delay(self, attempt: int) -> float:
        return float(min(self.max_delay, self.base * self.factor**attempt))


def with_retry(
    fn: Callable[[], T],
    *,
    attempts: int,
    backoff: Backoff,
    retry_on: tuple[type[BaseException], ...],
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """Call `fn`, retrying only the listed errors. The last error is raised, never swallowed.
    A guard refusal is never retried. An error's `retry_after` (seconds) is waited out; one longer than
    `backoff.max_delay` is raised at once, since retrying before the server's wait is over burns attempts."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")
    for attempt in range(attempts - 1):
        try:
            return fn()
        except GuardRefused:
            raise
        except retry_on as err:
            wait = getattr(err, "retry_after", None) or 0.0
            if wait > backoff.max_delay:
                raise
            sleep(max(backoff.delay(attempt), wait))
    return fn()


def idempotency_key(action: Action, body: Mapping[str, Any]) -> str:
    """Same call, same body (in any key order) -> same key, so a retried write is applied once."""
    blob = json.dumps({"s": action.system, "o": action.operation, "m": action.method.upper(), "t": action.target,
                       "b": body}, sort_keys=True, separators=(",", ":"), default=str)  # fmt: skip
    return hashlib.sha256(blob.encode()).hexdigest()


class DeadLetterQueue:
    """Failed items wait here, on disk, until replayed. Writes are atomic, so a crash never loses the queue.
    An item's id is the hash of its content, so putting the same item twice keeps one copy."""

    # shortcut: one JSON file rewritten on each put, with no lock, so only one writer may run at a time; move it
    # to a warehouse table when a second writer (a live webhook handler) exists.

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, dict[str, Any]]:
        if not self.path.exists():
            return {}
        data: dict[str, dict[str, Any]] = json.loads(self.path.read_text(encoding="utf-8"))
        return data

    def _write(self, items: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".dlq-")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(items, fh, sort_keys=True)
        os.replace(tmp, self.path)

    def put(self, item: Mapping[str, Any], reason: str) -> str:
        items = self._read()
        item_id = hashlib.sha256(json.dumps(item, sort_keys=True, default=str).encode()).hexdigest()[:32]
        items[item_id] = {"item": dict(item), "reason": reason}
        self._write(items)
        return item_id

    def list(self) -> dict[str, dict[str, Any]]:
        return self._read()

    def replay(self, item_id: str, handler: Callable[[Mapping[str, Any]], object]) -> None:
        """Run `handler` on the item; it leaves the queue only if the handler succeeds."""
        items = self._read()
        if item_id not in items:
            raise KeyError(item_id)
        handler(items[item_id]["item"])
        items = self._read()  # the handler may have queued items of its own
        items.pop(item_id, None)
        self._write(items)
