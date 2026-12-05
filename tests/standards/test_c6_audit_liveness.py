"""Criterion 6: the daily audit runs on every PR as the schedule runs it, and a broken or quiet audit fails PRs."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import audit_freshness as af
import gh_api
import pytest
import standards as s
import yaml
from std_helpers import edit, write

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def test_the_repo_meets_criterion_6() -> None:
    assert s.check_scheduled_workflows(ROOT) == []
    std = yaml.safe_load((ROOT / ".github/workflows/standards.yml").read_text(encoding="utf-8"))
    assert std["jobs"]["audit-parity"]["uses"] == "./.github/workflows/audit.yml"
    fresh = std["jobs"]["freshness"]
    assert fresh["needs"] == "audit-parity" and fresh["if"] == "always()"
    assert fresh["permissions"] == {"contents": "read", "actions": "read", "issues": "read",
                                  "pull-requests": "read"}


@pytest.mark.planted(criterion=6)
def test_planted_unwatched_schedule_and_unwired_parity(copy: Path) -> None:
    write(copy, ".github/workflows/nightly.yml", 'name: n\non:\n  schedule:\n    - cron: "0 1 * * *"\njobs: {}\n')
    edit(copy, ".github/workflows/audit.yml", "\n  workflow_call:\n", "\n")
    edit(copy, ".github/workflows/scorecard.yml", "\n  schedule:", "\n  xschedule:")
    (copy / ".github/workflows/standards.yml").unlink()
    assert s.check_scheduled_workflows(copy) == [
        ".github/workflows/nightly.yml: a scheduled workflow must be declared in allowlist.toml [[scheduled]] with "
        "its watch", "allowlist.toml: .github/workflows/scorecard.yml is declared as scheduled but has no schedule",
        "audit.yml: must be callable (workflow_call) so every PR runs it as the schedule does",
        "standards.yml: must run audit.yml on every pull request (parity)",
        "standards.yml: must run the audit freshness check"]


@pytest.mark.planted(criterion=6)
@pytest.mark.parametrize("text", [
    'name: n\non: {schedule: [{cron: "0 1 * * *"}]}\njobs: {}\n',
    'name: n\n"on":\n    schedule:\n        - cron: "0 1 * * *"\njobs: {}\n',
    'name: n\non: schedule\njobs: {}\n',
])  # fmt: skip
def test_planted_schedule_in_another_spelling(copy: Path, text: str) -> None:
    write(copy, ".github/workflows/nightly.yml", text)
    assert s.check_scheduled_workflows(copy) == [
        ".github/workflows/nightly.yml: a scheduled workflow must be declared in allowlist.toml [[scheduled]] with "
        "its watch"]


def run(hours_ago: float, event: str = "schedule", conclusion: str = "success", status: str = "completed") -> dict[str, Any]:
    at = (NOW - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"created_at": at, "event": event, "conclusion": conclusion, "status": status}


def verdict(runs: list[dict[str, Any]], state: str = "active", label: bool = False, parity: bool = True) -> af.Verdict:
    return af.evaluate(state, runs, NOW, fix_label=label, parity_green=parity)


def test_a_fresh_green_audit_passes() -> None:
    assert verdict([run(3), run(27), run(1, status="in_progress", conclusion="")]) == af.Verdict(True, (), ())


@pytest.mark.planted(criterion=6)
@pytest.mark.parametrize(("runs", "state", "error"), [
    ([run(3)], "disabled_inactivity", "the audit workflow is disabled_inactivity, so the daily schedule is not running"),
    ([run(2, conclusion="failure"), run(26)], "active",
     "the latest scheduled audit (2026-12-10T10:00:00Z) ended failure, with no green run since"),
    ([run(80)], "active", "the last green audit on main was 80 hours ago (limit 72)"),
    ([run(5, conclusion="failure")], "active", "no green audit on main in the last 72 hours"),
])  # fmt: skip
def test_planted_broken_or_quiet_audit_fails(runs: list[dict[str, Any]], state: str, error: str) -> None:
    v = verdict(runs, state)
    assert not v.ok and error in v.errors


def test_a_late_schedule_warns_at_48_hours_and_a_hand_run_clears_a_failure() -> None:
    late = verdict([run(50)])
    assert late.ok and late.warnings == ("the last green audit on main was 50 hours ago: check the schedule (it "
                                         "fails at 72)",)  # fmt: skip
    assert verdict([run(1, event="workflow_dispatch"), run(5, conclusion="failure")]).ok


def test_the_fix_label_passes_only_with_a_green_parity_run() -> None:
    broken = [run(2, conclusion="failure")]
    assert not verdict(broken, label=True, parity=False).ok
    assert not verdict(broken, label=False, parity=True).ok
    assert verdict([run(3)], parity=False).errors == ("this pull request's own audit run (audit parity) did not pass",)
    allowed = verdict(broken, label=True, parity=True)
    assert allowed.ok and allowed.errors == () and all(w.startswith("allowed by fixes-audit") for w in allowed.warnings)


class GitHub:
    """A fake `gh api`: path prefix -> JSON answer, or an exception to raise."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    def __call__(self, args: list[str]) -> str:
        self.calls.append(args[0])
        for prefix, answer in self.answers.items():
            if args[0].startswith(prefix):
                if isinstance(answer, BaseException):
                    raise answer
                return answer if isinstance(answer, str) else json.dumps(answer)
        raise gh_api.ApiError(f"no fake for {args[0]}")


WF = "repos/o/r/actions/workflows/audit.yml"


def main(gh: GitHub, **env: str) -> tuple[int, list[str]]:
    said: list[str] = []
    code = af.main({"REPO": "o/r", **env}, gh, sleep=lambda s: None, now=NOW, say=said.append)
    return code, said


def test_main_reads_github_and_reports() -> None:
    gh = GitHub({f"{WF}/runs": {"workflow_runs": [run(50)]}, WF: {"state": "active"}})
    code, said = main(gh, PARITY_RESULT="success")
    assert code == 0 and said[0].startswith("::warning title=audit freshness::") and said[-1] == "audit freshness: pass"
    gh = GitHub({f"{WF}/runs": {"workflow_runs": []}, WF: {"state": "active"}})
    code, said = main(gh, PR_NUMBER="7", PR_LABELS="[]", PARITY_RESULT="success")
    assert code == 1 and said[0].startswith("::error title=audit freshness::no green audit") and \
        "run the audit by hand" in said[0] and said[-1] == "audit freshness: FAIL"


def test_main_fails_closed_when_github_cannot_be_read() -> None:
    gh = GitHub({WF: gh_api.ApiError("boom")})
    code, said = main(gh)
    assert code == 1 and said == ["::error title=audit freshness::GitHub read failed twice: " + WF + "; re-run this check"]
    assert gh.calls == [WF, WF]  # one retry, then no cached answer


def test_main_honours_a_writers_fix_label() -> None:
    gh = GitHub({f"{WF}/runs": {"workflow_runs": [run(2, conclusion="failure")]}, WF: {"state": "active"},
                 "repos/o/r/issues/7/events": [{"event": "labeled", "label": {"name": "fixes-audit"},
                                                "actor": {"login": "owner"}}],
                 "repos/o/r/collaborators/owner/permission": {"permission": "admin"}})  # fmt: skip
    assert main(gh, PR_NUMBER="7", PR_LABELS='["fixes-audit"]', PARITY_RESULT="success")[0] == 0


@pytest.mark.planted(criterion=6)
@pytest.mark.parametrize(("events", "permission"), [
    ([{"event": "labeled", "label": {"name": "fixes-audit"}, "actor": {"login": "bot"}}], "triage"),
    ([{"event": "labeled", "label": {"name": "fixes-audit"}, "actor": {"login": "owner"}},
      {"event": "labeled", "label": {"name": "fixes-audit"}, "actor": {}}], "admin"),
    ([{"event": "labeled", "label": {"name": "other"}, "actor": {"login": "owner"}}], "admin"),
])  # fmt: skip
def test_planted_label_from_someone_without_write_access(events: list[dict[str, Any]], permission: str) -> None:
    gh = GitHub({"repos/o/r/issues/7/events": events, "repos/o/r/collaborators/": {"permission": permission}})
    assert gh_api.label_trusted("o/r", 7, "fixes-audit", ["fixes-audit"], gh, sleep=lambda s: None) is False
    assert gh_api.label_trusted("o/r", 7, "fixes-audit", [], gh, sleep=lambda s: None) is False


def test_get_retries_once_on_bad_json_then_succeeds() -> None:
    answers = iter(["not json", '{"ok": 1}'])
    slept: list[float] = []
    assert gh_api.get("x", lambda a: next(answers), slept.append) == {"ok": 1} and slept == [5]


def test_run_gh_raises_on_a_failed_command(monkeypatch: pytest.MonkeyPatch) -> None:
    class Done:
        def __init__(self, code: int) -> None:
            self.returncode, self.stdout = code, '{"a": 1}'

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done(1))
    with pytest.raises(gh_api.ApiError, match="gh api repos/x: exit 1"):
        gh_api.run_gh(["repos/x"])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: Done(0))
    assert gh_api.run_gh(["repos/x"]) == '{"a": 1}'
