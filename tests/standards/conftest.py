"""Guards on the guards (CLAUDE.md, anti-vacuity).

- Every planted-violation test carries `@pytest.mark.planted(criterion=N)` and is listed in planted.toml; test_meta
  checks the two match and that each criterion 1 to 8 has one.
- In CI, any skip or expected failure in this folder is a failure, so no standard can be quietly switched off; a
  planted test is never allowed to skip or xfail, in CI or not. With xfail_strict, an unexpected pass fails too.
- A test file here that skips itself whole (`pytest.skip(allow_module_level=True)`, `importorskip`) fails, in CI
  or not: that skip happens at collection, before any test report.
- In CI, a run that collects this whole folder fails unless every listed planted test was collected and passed.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from std_helpers import copy_repo

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
with (HERE / "planted.toml").open("rb") as f:
    REGISTRY: dict[str, int] = {p["id"]: p["criterion"] for p in tomllib.load(f)["planted"]}
PASSED: set[str] = set()
COLLECTED: set[str] = set()


def _rel(item: pytest.Item) -> str:
    return Path(str(item.path)).resolve().relative_to(REPO).as_posix() + "::" + item.name.split("[", 1)[0]


def _mine(item: pytest.Item) -> bool:
    return Path(str(item.path)).resolve().parent == HERE


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    COLLECTED.update(_rel(i) for i in items if _mine(i))


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Generator[None, Any, None]:
    outcome = yield
    rep = outcome.get_result()
    if rep.skipped and Path(str(collector.path)).resolve().parent == HERE:
        rep.outcome = "failed"
        rep.longrepr = "standards: a standards test file may not skip itself"


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Any, None]:
    outcome = yield
    rep = outcome.get_result()
    if not _mine(item):
        return
    planted = item.get_closest_marker("planted") is not None
    if (rep.skipped or hasattr(rep, "wasxfail")) and (planted or os.environ.get("CI")):
        rep.outcome = "failed"
        rep.longrepr = f"standards: {'a planted test' if planted else 'a standards test in CI'} may not skip or xfail"
    if rep.when == "call" and rep.passed and planted:
        PASSED.add(_rel(item))


def pytest_sessionfinish(session: pytest.Session) -> None:
    whole = all(k in COLLECTED for k in REGISTRY) or not COLLECTED
    if not (os.environ.get("CI") and COLLECTED and whole):
        return
    missing = sorted(k for k in REGISTRY if k not in PASSED)
    if missing:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        print("\nstandards: planted tests that did not pass: " + ", ".join(missing))


@pytest.fixture
def copy(tmp_path: Path) -> Path:
    return copy_repo(tmp_path)
