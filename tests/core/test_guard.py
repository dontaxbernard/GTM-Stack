import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from gtm_stack import core as g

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
    with pytest.raises(g.GuardRefused) as err:
        g.guarded(POLICY, audit=audit, approve=lambda a: True)(ran.append)(action)
    assert err.value.result.rule_id == rule
    assert ran == []
    assert [(r["decision"], r["rule_id"]) for r in audit.records] == [("deny", rule)]


def test_internal_error_denies() -> None:
    broken = g.Policy(reads={})
    object.__setattr__(broken, "reads", None)  # a policy damaged after it was built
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
    assert (no_approver.value.result.rule_id, no_approver.value.result.reason) == ("GG6", "not approved")
    with pytest.raises(g.GuardRefused) as said_no:
        g.guarded(POLICY, audit=audit, approve=lambda a: False)(client)(WRITE)
    assert said_no.value.result.rule_id == "GG6"
    # Only a literal True approves: a truthy string is not a yes.
    with pytest.raises(g.GuardRefused) as truthy:
        g.guarded(POLICY, audit=audit, approve=lambda a: "yes")(client)(WRITE)  # type: ignore[arg-type,return-value]
    assert truthy.value.result.rule_id == "GG6"
    assert ran == []


    def broken(a: g.Action) -> bool:
        raise RuntimeError("approval service down")

    with pytest.raises(g.GuardRefused) as crashed:
        g.guarded(POLICY, audit=audit, approve=broken)(client)(WRITE)
    assert (crashed.value.result.rule_id, crashed.value.result.reason) == ("GG6", "approval error: RuntimeError")
    assert [r["outcome"] for r in audit.records] == ["not_approved", "not_approved", "not_approved", "approver_error"]
    assert ran == []
    g.guarded(POLICY, audit=audit, approve=lambda a: True)(client)(WRITE)
    assert ran == [WRITE]
    assert [r["decision"] for r in audit.records] == ["deny", "deny", "deny", "deny", "allow"]


def test_guarded_refuses_calls_without_an_action() -> None:
    audit = g.ListAudit()
    wrapped = g.guarded(POLICY, audit=audit)(lambda *a: "ran")
    with pytest.raises(g.GuardRefused) as empty:
        wrapped()
    with pytest.raises(g.GuardRefused) as wrong:
        wrapped("not an action")
    assert (empty.value.result.rule_id, wrong.value.result.rule_id) == ("GG1", "GG1")
    assert [(r["decision"], r["rule_id"]) for r in audit.records] == [("deny", "GG1"), ("deny", "GG1")]
    with pytest.raises(g.GuardRefused) as unknown:
        g.guarded(POLICY, audit=audit)(lambda a: "ran")(g.Action("crm", "nope", "GET", "/"))
    assert unknown.value.result.rule_id == "GG3"


def test_audit_target_handles_paths_and_unparsable_urls() -> None:
    ok = g.GuardDecision(g.Decision.DENY, "GG1", "x")
    assert g.audit_record(g.Action("s", "o", "GET", "/p?q=1"), ok)["target"] == "/p"
    assert g.audit_record(g.Action("s", "o", "GET", "http://[bad"), ok)["target"] == "<unparsable>"


def test_retry_retries_listed_errors_then_raises_last() -> None:
    slept: list[float] = []
    attempts: Iterator[Exception | str] = iter([ConnectionError("1"), ConnectionError("2"), "done"])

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
    with pytest.raises(g.GuardRefused) as err:
        g.with_retry(refused, attempts=5, backoff=g.Backoff(), retry_on=(OSError,), sleep=lambda s: None)
    assert err.value.result.rule_id == "GG2"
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


TARGETED = g.Policy(reads={"crm": frozenset({"get_account", "list"})}, writes={"crm": frozenset({"merge_accounts"})},
                    targets={"crm.get_account": "https://crm.test/v1/accounts/",
                             "crm.merge_accounts": "https://crm.test/v1/merge"})  # fmt: skip


@pytest.mark.parametrize(
    ("target", "decision", "rule"),
    [
        ("https://crm.test/v1/accounts", g.Decision.ALLOW, "GG5"),
        ("https://crm.test/v1/accounts/acc-1?x=1", g.Decision.ALLOW, "GG5"),
        ("https://evil.test/v1/accounts/acc-1", g.Decision.DENY, "GG7"),  # another host
        ("http://crm.test/v1/accounts/acc-1", g.Decision.DENY, "GG7"),  # another scheme
        ("https://crm.test/v1/accountsx", g.Decision.DENY, "GG7"),  # shares only a prefix
        ("https://crm.test/v1/accounts/../admin", g.Decision.DENY, "GG7"),
        ("https://crm.test/v1/accounts/%2e%2e/admin", g.Decision.DENY, "GG7"),  # encoded step up
        ("https://crm.test/v1/accounts/.%2E/admin", g.Decision.DENY, "GG7"),
        ("https://crm.test/v1/accounts/a%40b.test", g.Decision.ALLOW, "GG5"),  # other encoded text is fine
        ("https://crm.test/v2/accounts/acc-1", g.Decision.DENY, "GG7"),
    ],
)
def test_targets_bind_each_operation_to_its_host_and_path(target: str, decision: g.Decision, rule: str) -> None:
    got = g.decide(g.Action("crm", "get_account", "GET", target), TARGETED)
    assert (got.decision, got.rule_id) == (decision, rule)


@pytest.mark.parametrize(("path", "ok"), [
    ("companies/notes/batch/read", True), ("companies/2-77/batch/read", True), ("companies/a_b/batch/read", True),
    ("companies/notes/batch/archive", False), ("companies/notes/batch/read/more", False), ("companies/notes/batch", False),
    ("companies/batch/read", False), ("companies//batch/read", False), ("companies/notes/x/batch/read", False),
    ("companies/notes%2Fbatch%2Farchive/batch/read", False), ("companies/../batch/read", False),
    ("companies/notes/batch/read%0A", False), ("companies/notes/batch/read/", False), ("deals/notes/batch/read", False),
    ("companies/*/batch/archive", False), ("companiesx/notes/batch/read", False),
])  # fmt: skip
def test_a_star_in_a_target_is_one_plain_name_and_the_rest_is_exact(path: str, ok: bool) -> None:
    """A read that is sent as a POST must never reach the address of a write."""
    policy = g.Policy(reads={"crm": frozenset({"links"})}, post_reads={"crm": frozenset({"links"})},
                      targets={"crm.links": "https://crm.test/v4/companies/*/batch/read"})  # fmt: skip
    got = g.decide(g.Action("crm", "links", "POST", f"https://crm.test/v4/{path}"), policy)
    assert (got.decision, got.rule_id) == ((g.Decision.ALLOW, "GG8") if ok else (g.Decision.DENY, "GG7"))


def test_targets_cover_writes_and_undeclared_targets_and_leave_old_policies_alone() -> None:
    assert g.decide(g.Action("crm", "merge_accounts", "POST", "https://crm.test/v1/merge"), TARGETED).rule_id == "GG6"
    assert g.decide(g.Action("crm", "merge_accounts", "POST", "https://x.test/v1/merge"), TARGETED).rule_id == "GG7"
    assert g.decide(g.Action("crm", "list", "GET", "https://crm.test/v1/list"), TARGETED).rule_id == "GG7"
    assert g.decide(g.Action("crm", "nope", "GET", "https://crm.test/v1/accounts"), TARGETED).rule_id == "GG3"
    assert g.decide(g.Action("crm", "get_account", "GET", "https://anywhere.test/x"), POLICY).rule_id == "GG5"


class Throttled(Exception):
    def __init__(self, wait: float | None) -> None:
        self.retry_after = wait


def test_retry_waits_out_retry_after_and_raises_when_it_is_beyond_the_cap() -> None:
    slept: list[float] = []
    script: Iterator[Exception | str] = iter([Throttled(4), Throttled(None), "done"])

    def flaky() -> str:
        item = next(script)
        if isinstance(item, Exception):
            raise item
        return item

    back = g.Backoff(base=1, factor=2, max_delay=5)
    assert g.with_retry(flaky, attempts=3, backoff=back, retry_on=(Throttled,), sleep=slept.append) == "done"
    assert slept == [4.0, 2.0]
    with pytest.raises(Throttled):
        g.with_retry(lambda: (_ for _ in ()).throw(Throttled(6)), attempts=3, backoff=back, retry_on=(Throttled,),
                     sleep=slept.append)  # fmt: skip
    assert slept == [4.0, 2.0]


def test_dead_letter_queue_keeps_one_copy_of_an_item_and_items_a_replay_adds(tmp_path: Path) -> None:
    q = g.DeadLetterQueue(tmp_path / "dlq.json")
    first = q.put({"page": 6}, "HTTP 503")
    assert q.put({"page": 6}, "HTTP 504") == first and q.list() == {first: {"item": {"page": 6}, "reason": "HTTP 504"}}
    q.replay(first, lambda item: q.put({"row": 1}, "bad row shape"))
    assert [v["item"] for v in q.list().values()] == [{"row": 1}]
