import json
from pathlib import Path

import gtm_guard as g
import pytest
from hypothesis import given
from hypothesis import strategies as st

POLICY = g.Policy(reads={"crm": frozenset({"get_account"})}, writes={"crm": frozenset({"merge_accounts"})})
READ = g.Action("crm", "get_account", "GET", "https://user:secret@crm.test/a/1?token=abc")
WRITE = g.Action("crm", "merge_accounts", "POST", "https://crm.test/merge", ("winner", "loser"))


def test_declared_read_is_allowed() -> None:
    assert g.decide(READ, POLICY) == g.GuardDecision(g.Decision.ALLOW, "GG5", "declared read")
    assert g.decide(g.Action("crm", "get_account", "head", "/a"), POLICY).decision is g.Decision.ALLOW


def test_declared_write_asks() -> None:
    assert g.decide(WRITE, POLICY).decision is g.Decision.ASK


@pytest.mark.parametrize(
    ("action", "rule"),
    [
        (g.Action("", "get_account", "GET", "/a"), "GG1"),  # malformed: empty field
        (g.Action("crm", "get_account", "TRACE", "/a"), "GG1"),  # malformed: unknown method
        (g.Action("billing", "get_invoice", "GET", "/i"), "GG2"),  # unknown system
        (g.Action("crm", "export_everything", "GET", "/x"), "GG3"),  # undeclared operation
        (g.Action("crm", "get_account", "DELETE", "/a"), "GG4"),  # read sent with a changing method
    ],
)
def test_every_deny_path(action: g.Action, rule: str) -> None:
    result = g.decide(action, POLICY)
    assert result.decision is g.Decision.DENY and result.rule_id == rule


@pytest.mark.parametrize(
    ("action", "rule"),
    [
        (g.Action("", "get_account", "GET", "/a"), "GG1"),
        (g.Action("billing", "get_invoice", "GET", "/i"), "GG2"),
        (g.Action("crm", "export_everything", "GET", "/x"), "GG3"),
        (g.Action("crm", "get_account", "DELETE", "/a"), "GG4"),
        (g.Action("crm", "get_account", None, "/a"), "GG0"),  # type: ignore[arg-type]
    ],
)
def test_every_deny_path_through_guarded_is_audited_and_never_runs(action: g.Action, rule: str) -> None:
    audit = g.ListAudit()
    ran: list[g.Action] = []
    with pytest.raises(g.GuardRefused):
        g.guarded(POLICY, audit=audit, approve=lambda a: True)(ran.append)(action)
    assert ran == []
    assert [(r["decision"], r["rule_id"]) for r in audit.records] == [("deny", rule)]


def test_internal_error_denies() -> None:
    broken = g.Policy(reads=None)  # type: ignore[arg-type]
    assert g.decide(READ, broken) == g.GuardDecision(g.Decision.DENY, "GG0", "guard error: TypeError")
    assert g.decide(g.Action("crm", "get_account", None, "/a"), POLICY).rule_id == "GG0"  # type: ignore[arg-type]


def test_write_only_system_is_known() -> None:
    p = g.Policy(reads={}, writes={"cal": frozenset({"book"})})
    assert g.decide(g.Action("cal", "book", "POST", "/b"), p).decision is g.Decision.ASK


def test_guarded_runs_reads_and_audits_without_payload_or_secrets() -> None:
    audit = g.ListAudit()
    calls: list[str] = []

    @g.guarded(POLICY, audit=audit)
    def client(action: g.Action, body: str) -> str:
        calls.append(body)
        return "ok"

    assert client(READ, "hello") == "ok"
    rec = audit.records[0]
    assert rec["decision"] == "allow" and rec["rule_id"] == "GG5"
    assert rec["target"] == "https://crm.test/a/1"
    assert "secret" not in json.dumps(audit.records) and "token" not in json.dumps(audit.records)
    assert "hello" not in json.dumps(audit.records)
    assert calls == ["hello"]


def test_guarded_write_needs_a_yes() -> None:
    audit = g.ListAudit()
    ran: list[g.Action] = []

    def client(action: g.Action) -> None:
        ran.append(action)

    with pytest.raises(g.GuardRefused) as no_approver:
        g.guarded(POLICY, audit=audit)(client)(WRITE)
    assert no_approver.value.result.reason == "not approved"
    with pytest.raises(g.GuardRefused):
        g.guarded(POLICY, audit=audit, approve=lambda a: False)(client)(WRITE)
    # Only a literal True approves: a truthy string is not a yes.
    with pytest.raises(g.GuardRefused):
        g.guarded(POLICY, audit=audit, approve=lambda a: "yes")(client)(WRITE)  # type: ignore[arg-type,return-value]
    assert ran == []


    def broken(a: g.Action) -> bool:
        raise RuntimeError("approval service down")

    with pytest.raises(g.GuardRefused) as crashed:
        g.guarded(POLICY, audit=audit, approve=broken)(client)(WRITE)
    assert crashed.value.result.reason == "approval error: RuntimeError"
    assert ran == []
    g.guarded(POLICY, audit=audit, approve=lambda a: True)(client)(WRITE)
    assert ran == [WRITE]
    assert [r["decision"] for r in audit.records] == ["deny", "deny", "deny", "deny", "allow"]


def test_guarded_refuses_calls_without_an_action() -> None:
    audit = g.ListAudit()
    wrapped = g.guarded(POLICY, audit=audit)(lambda *a: "ran")
    with pytest.raises(g.GuardRefused):
        wrapped()
    with pytest.raises(g.GuardRefused):
        wrapped("not an action")
    assert [(r["decision"], r["rule_id"]) for r in audit.records] == [("deny", "GG1"), ("deny", "GG1")]
    with pytest.raises(g.GuardRefused):
        g.guarded(POLICY, audit=audit)(lambda a: "ran")(g.Action("crm", "nope", "GET", "/"))


def test_audit_target_handles_paths_and_unparsable_urls() -> None:
    ok = g.GuardDecision(g.Decision.DENY, "GG1", "x")
    assert g.audit_record(g.Action("s", "o", "GET", "/p?q=1"), ok)["target"] == "/p"
    assert g.audit_record(g.Action("s", "o", "GET", "http://[bad"), ok)["target"] == "<unparsable>"


def test_retry_retries_listed_errors_then_raises_last() -> None:
    slept: list[float] = []
    attempts = iter([ConnectionError("1"), ConnectionError("2"), "done"])

    def flaky() -> str:
        item = next(attempts)
        if isinstance(item, Exception):
            raise item
        return item

    back = g.Backoff(base=1, factor=2, max_delay=1.5)
    assert g.with_retry(flaky, attempts=3, backoff=back, retry_on=(ConnectionError,), sleep=slept.append) == "done"
    assert slept == [1.0, 1.5]

    def always() -> None:
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        g.with_retry(always, attempts=2, backoff=back, retry_on=(ConnectionError,), sleep=slept.append)


def test_retry_never_retries_unlisted_errors_or_guard_refusals() -> None:
    count = [0]

    def boom() -> None:
        count[0] += 1
        raise ValueError("bad")

    with pytest.raises(ValueError):
        g.with_retry(boom, attempts=5, backoff=g.Backoff(), retry_on=(ConnectionError,), sleep=lambda s: None)
    assert count[0] == 1

    def refused() -> None:
        count[0] += 1
        raise g.GuardRefused(g.GuardDecision(g.Decision.DENY, "GG2", "x"))

    # GuardRefused is a PermissionError (an OSError); retrying OSError must still not retry a refusal.
    with pytest.raises(g.GuardRefused):
        g.with_retry(refused, attempts=5, backoff=g.Backoff(), retry_on=(OSError,), sleep=lambda s: None)
    assert count[0] == 2
    with pytest.raises(ValueError):
        g.with_retry(lambda: None, attempts=0, backoff=g.Backoff(), retry_on=(OSError,))


@given(st.dictionaries(st.text(max_size=5), st.integers(), max_size=6))
def test_idempotency_key_ignores_key_order(body: dict[str, int]) -> None:
    reordered = dict(reversed(list(body.items())))
    assert g.idempotency_key(WRITE, body) == g.idempotency_key(WRITE, reordered)


def test_idempotency_key_changes_with_the_call() -> None:
    assert g.idempotency_key(WRITE, {"a": 1}) != g.idempotency_key(WRITE, {"a": 2})
    assert g.idempotency_key(WRITE, {}) != g.idempotency_key(READ, {})
    assert g.idempotency_key(WRITE, {}) == g.idempotency_key(g.Action(*WRITE.__dict__.values()), {})


def test_dead_letter_queue_survives_and_keeps_items_on_failed_replay(tmp_path: Path) -> None:
    path = tmp_path / "q" / "dlq.json"
    q = g.DeadLetterQueue(path)
    assert q.list() == {}
    item_id = q.put({"account_id": "acc-1"}, "timeout")
    # A fresh queue object reads the same file: nothing lives only in memory.
    again = g.DeadLetterQueue(path)
    assert again.list()[item_id] == {"item": {"account_id": "acc-1"}, "reason": "timeout"}

    def fail(item: object) -> None:
        raise ConnectionError("still down")

    with pytest.raises(ConnectionError):
        again.replay(item_id, fail)
    assert item_id in again.list()
    seen: list[object] = []
    again.replay(item_id, seen.append)
    assert seen == [{"account_id": "acc-1"}] and again.list() == {}
    with pytest.raises(KeyError):
        again.replay(item_id, seen.append)
    assert not list(path.parent.glob(".dlq-*"))
