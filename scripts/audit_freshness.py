"""Audit liveness (CLAUDE.md, criterion 6): fail the pull request when the daily audit is broken or has gone quiet.

Broken fails at once, at any age: the audit workflow is not active (GitHub turns a schedule off after 60 days
without repository activity), or the latest scheduled run on main failed and no green run came after it. Late fails
at 72 hours: no green audit run on main, scheduled or run by hand, in that time; from 48 hours it only warns. A pull
request labelled `fixes-audit` by someone with write access passes when its own parity run (the audit, run as the
schedule runs it) is green. A GitHub read that fails twice fails the check: no cached answer stands in for a live
one. False alarm: run the audit by hand (Actions, audit, Run workflow); a green run clears the check. Usage in CI:
python scripts/audit_freshness.py (env: REPO, PR_NUMBER, PR_LABELS as JSON, PARITY_RESULT)
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import gh_api

FAIL_AFTER = timedelta(hours=72)
WARN_AFTER = timedelta(hours=48)
WORKFLOW = "audit.yml"
LABEL = "fixes-audit"


@dataclass(frozen=True)
class Verdict:
    ok: bool
    errors: tuple[str, ...]
    warnings: tuple[str, ...]


def _at(run: Mapping[str, Any]) -> datetime:
    return datetime.strptime(str(run["created_at"]), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def evaluate(state: str, runs: Sequence[Mapping[str, Any]], now: datetime, *, fix_label: bool,
             parity_green: bool) -> Verdict:  # fmt: skip
    """`runs`: the audit workflow's runs on main, any order."""
    errors: list[str] = []
    warnings: list[str] = []
    done = sorted((r for r in runs if r.get("status") == "completed"), key=_at, reverse=True)
    if state != "active":
        errors.append(f"the audit workflow is {state}, so the daily schedule is not running")
    scheduled = [r for r in done if r.get("event") == "schedule"]
    green = [r for r in done if r.get("conclusion") == "success"]
    if scheduled and scheduled[0].get("conclusion") != "success" and not (green and _at(green[0]) > _at(scheduled[0])):
        errors.append(f"the latest scheduled audit ({scheduled[0]['created_at']}) ended "
                      f"{scheduled[0].get('conclusion')}, with no green run since")
    age = now - _at(green[0]) if green else None
    if age is None or age > FAIL_AFTER:
        errors.append("no green audit on main in the last 72 hours" if age is None else
                      f"the last green audit on main was {age.total_seconds() / 3600:.0f} hours ago (limit 72)")
    elif age > WARN_AFTER:
        warnings.append(f"the last green audit on main was {age.total_seconds() / 3600:.0f} hours ago: check the "
                        "schedule (it fails at 72)")  # fmt: skip
    if not parity_green:  # this pull request's own audit, run as the schedule runs it; no label waives it
        return Verdict(False, ("this pull request's own audit run (audit parity) did not pass", *errors),
                       tuple(warnings))  # fmt: skip
    if errors and fix_label:
        return Verdict(True, (), (*warnings, *(f"allowed by {LABEL}: {e}" for e in errors)))
    return Verdict(not errors, tuple(errors), tuple(warnings))


def main(env: Mapping[str, str] | None = None, run: gh_api.Runner = gh_api.run_gh,
         sleep: Callable[[float], None] = time.sleep, now: datetime | None = None,
         say: Callable[[str], None] = print) -> int:  # fmt: skip
    env = os.environ if env is None else env
    repo = env["REPO"]
    try:
        wf = gh_api.get(f"repos/{repo}/actions/workflows/{WORKFLOW}", run, sleep)
        runs = gh_api.get(f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?branch=main&per_page=50", run, sleep)
        labels = json.loads(env.get("PR_LABELS") or "[]")
        number = int(env.get("PR_NUMBER") or 0)
        fix = bool(number) and gh_api.label_trusted(repo, number, LABEL, labels, run, sleep)
    except gh_api.ApiError as err:
        say(f"::error title=audit freshness::{err}; re-run this check")
        return 1
    v = evaluate(str(wf.get("state")), runs.get("workflow_runs", []), now or datetime.now(UTC), fix_label=fix,
                 parity_green=env.get("PARITY_RESULT") == "success")  # fmt: skip
    for w in v.warnings:
        say(f"::warning title=audit freshness::{w}")
    for e in v.errors:
        say(f"::error title=audit freshness::{e}. If the schedule is only late, run the audit by hand "
            "(Actions, audit, Run workflow) and re-run this check.")  # fmt: skip
    say("audit freshness: " + ("pass" if v.ok else "FAIL"))
    return 0 if v.ok else 1


if __name__ == "__main__":
    sys.exit(main())
