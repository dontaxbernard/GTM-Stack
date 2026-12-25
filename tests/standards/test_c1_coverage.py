"""Criterion 1: 100% coverage with negative tests that assert the refusal they expect."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import standards as s
from std_helpers import edit, write

from gtm_stack import core as g
from gtm_stack.core import client as c

ROOT = Path(__file__).resolve().parents[2]


def test_the_repo_meets_criterion_1() -> None:
    assert s.check_coverage_gate(ROOT) == []
    assert s.check_pragmas(ROOT) == []
    assert s.check_raises(ROOT) == []
    assert s.check_guard_raises(ROOT) == []
    assert s.guard_rules(ROOT) == [f"GG{n}" for n in range(9)]


@pytest.mark.planted(criterion=1)
def test_planted_second_pragma_in_a_file_that_already_has_one(copy: Path) -> None:
    rel = "src/gtm_stack/calendar_booking/__init__.py"
    edit(copy, rel, '\n\nig.ENABLE_GATES["calendar"]', '\nX = 1  # pragma: no cover\n\nig.ENABLE_GATES["calendar"]')
    assert s.check_pragmas(copy) == [f"{rel}: 2 'pragma: no cover' (baseline 1); a change needs the pragma-change "
                                     "label and a 'Pragma change:' line in the PR body"]  # fmt: skip
    write(copy, "scripts/new_tool.py", "Y = 2  #  pragma:  no   cover\n")
    assert any(v.startswith("scripts/new_tool.py: 1 ") for v in s.check_pragmas(copy))


@pytest.mark.planted(criterion=1)
def test_planted_weaker_coverage_gate(copy: Path) -> None:
    edit(copy, ".github/workflows/ci.yml", "--cov-fail-under=100", "--cov-fail-under=95")
    edit(copy, "pyproject.toml", "branch = true", "branch = false")
    edit(copy, "pyproject.toml", 'source = ["src", "scripts", "tools"]', 'source = ["src"]')
    assert len(s.check_coverage_gate(copy)) == 3


@pytest.mark.planted(criterion=1)
@pytest.mark.parametrize(("old", "new"), [
    ("      - name: Tests with 100% coverage\n", "      - name: Tests with 100% coverage\n        if: false\n"),
    ("run: python -m pytest --cov", "run: echo skipped # python -m pytest --cov"),
])  # fmt: skip
def test_planted_coverage_gate_switched_off_but_still_written(copy: Path, old: str, new: str) -> None:
    edit(copy, ".github/workflows/ci.yml", old, new)
    assert s.check_coverage_gate(copy) == ["ci.yml: an unconditional pytest step must keep --cov-fail-under=100"]


@pytest.mark.planted(criterion=1)
def test_planted_exception_no_test_asserts(copy: Path) -> None:
    write(copy, "src/gtm_stack/core/lost.py", "class LostError(Exception):\n    pass\n\n\ndef f() -> None:\n"
                                              "    raise LostError('x')\n")  # fmt: skip
    write(copy, "tests/core/test_lost.py", "import pytest\n\n\ndef test_x() -> None:\n"
                                           "    with pytest.raises((Exception, KeyError)):\n        raise KeyError\n")  # fmt: skip
    found = s.check_raises(copy)
    assert any("pytest.raises must name the refusal" in v for v in found)
    assert any("raises LostError, but no test asserts it" in v for v in found)


GUARD_TEST = '''import pytest
from gtm_stack import core as g


def test_unbound() -> None:
    with pytest.raises(g.GuardRefused):
        raise g.GuardRefused(g.GuardDecision(g.Decision.DENY, "GG4", "x"))


def test_bound_but_unchecked() -> None:
    with pytest.raises(g.GuardRefused) as err:
        raise g.GuardRefused(g.GuardDecision(g.Decision.DENY, "GG4", "x"))
    assert err.value.result.reason == "x"
'''


@pytest.mark.planted(criterion=1)
def test_planted_guard_test_that_does_not_assert_the_rule(copy: Path) -> None:
    write(copy, "tests/core/test_lazy_guard.py", GUARD_TEST)
    assert [v.split(": ", 1)[1] for v in s.check_guard_raises(copy)] == [
        "test_unbound must assert <err>.value.result.rule_id",
        "test_bound_but_unchecked must assert <err>.value.result.rule_id"]


@pytest.mark.planted(criterion=1)
def test_planted_wrong_rule_id_fails_the_test() -> None:
    """A refusal for the wrong reason must not pass a test that expects another: GG4 is not GG6."""
    policy = g.Policy(reads={"crm": frozenset({"get"})}, writes={"crm": frozenset({"put"})})
    with pytest.raises(g.GuardRefused) as err:
        g.guarded(policy, audit=g.ListAudit())(lambda a: None)(g.Action("crm", "get", "DELETE", "/x"))
    assert err.value.result.rule_id == "GG4"
    with pytest.raises(AssertionError):
        assert err.value.result.rule_id == "GG6"


class Never:
    def __init__(self) -> None:
        self.sent: list[c.Request] = []

    def send(self, request: c.Request, timeout: float) -> c.Response:
        self.sent.append(request)
        return c.Response(200, {}, b"{}")


POLICY = g.Policy(reads={"crm": frozenset({"get", "search"})}, writes={"crm": frozenset({"put"})},
                  targets={"crm.get": "https://crm.test/v1/a", "crm.search": "https://crm.test/v1/s",
                           "crm.put": "https://crm.test/v1/a"},
                  post_reads={"crm": frozenset({"search"})})  # fmt: skip
CASES: list[tuple[str, Any]] = [
    ("GG2", ("other", "get", "GET", "/v1/a")), ("GG3", ("crm", "drop", "GET", "/v1/a")),
    ("GG4", ("crm", "get", "PATCH", "/v1/a")), ("GG5", ("crm", "get", "GET", "/v1/a/1")),
    ("GG6", ("crm", "put", "PATCH", "/v1/a/1")), ("GG7", ("crm", "get", "GET", "/v1/other")),
    ("GG8", ("crm", "search", "POST", "/v1/s")),
]


@pytest.mark.parametrize(("rule", "call"), CASES)
def test_each_guard_rule_decides_audits_and_sends_only_when_allowed(rule: str, call: Any) -> None:
    """The decision asserted three ways: the rule id, one audit record with it, and the transport."""
    system, op, method, path = call
    t, audit = Never(), g.ListAudit()
    cl = c.Client(system, "https://crm.test", POLICY, transport=t, audit=audit, monitor=c.Monitor(), attempts=1)
    if rule in ("GG5", "GG8"):
        cl.call(op, method, path, body={"q": 1} if method == "POST" else None)
        assert len(t.sent) == 1
    else:
        with pytest.raises(g.GuardRefused) as err:
            cl.call(op, method, path, body={"q": 1} if method != "GET" else None)
        assert err.value.result.rule_id == rule
        assert t.sent == []
    assert [r["rule_id"] for r in audit.records] == [rule]


@pytest.mark.parametrize(("rule", "args"), [("GG0", (g.Action("crm", "get", None, "/a"),)), ("GG1", ())])  # type: ignore[arg-type]
def test_malformed_calls_and_guard_errors_are_denied_and_audited(rule: str, args: tuple[Any, ...]) -> None:
    ran: list[object] = []
    audit = g.ListAudit()
    with pytest.raises(g.GuardRefused) as err:
        g.guarded(POLICY, audit=audit)(lambda *a: ran.append(a))(*args)
    assert err.value.result.rule_id == rule
    assert ran == [] and [r["rule_id"] for r in audit.records] == [rule]
