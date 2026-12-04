"""Criterion 8: PR bodies follow the house shape, and CLAUDE.md lists exactly what the tests enforce."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import gh_api
import pr_checks as pc
import pytest
import standards as s
from std_helpers import edit, write

ROOT = Path(__file__).resolve().parents[2]
GOOD = """<!-- claude-projects-attribution: {"github_login":"someone"} -->
_Requested by **Someone** · [project thread](https://claude.ai/x)_

## Objective

Keep standards up front.

## What shipped

- A thing

## Results

Numbers.

## Verified

- Tests

## Known limits

- None
"""


def test_the_repo_meets_criterion_8() -> None:
    assert s.check_pr_templates(ROOT) == []
    assert s.check_claude_md(ROOT) == []


def pr(body: str, login: str = "someone", **extra: Any) -> dict[str, Any]:
    return {"body": body, "user": {"login": login}, "number": 7, "labels": [], **extra}


def test_a_house_style_body_passes() -> None:
    assert pc.check_body(pr(GOOD), {}, False, False) == []


@pytest.mark.planted(criterion=8)
@pytest.mark.parametrize(("body", "problem"), [
    (GOOD.split("\n", 2)[2], "the PR body must start with the two attribution lines"),
    (GOOD.replace("## Results", "## Outcome"), "the PR body needs the sections Objective, What shipped, Results, "
                                               "Verified, Known limits, in that order"),
    (GOOD.replace("Numbers.", "Matches the JD line."), "the PR body has job-description wording"),
    (GOOD.replace("Numbers.", "The council agreed."), "the PR body has review-council narration"),
    (GOOD.replace("Numbers.", "EGM reviewed the spec."), "the PR body has design-review persona narration"),
    (GOOD.replace("Numbers.", "Ponytail passed."), "the PR body has code-simplicity review narration"),
    (GOOD.replace("Numbers.", "## Why this and not a hook"), "the PR body has a 'why this and not X' section"),
])  # fmt: skip
def test_planted_off_style_body(body: str, problem: str) -> None:
    assert problem in pc.check_body(pr(body), {}, False, False)


@pytest.mark.planted(criterion=8)
def test_planted_vendor_name_in_a_bot_body_and_unlabelled_pragma_change() -> None:
    fake = "zqbodyvendorzq"
    banned = {hashlib.sha256(fake.encode()).hexdigest(): len(fake)}
    assert pc.check_body(pr(f"Bump {fake}", login="dependabot[bot]"), banned, True, False) == [
        f"the PR body names a vendor ({fake})"]
    assert pc.check_body(pr("Bump x", login="dependabot[bot]"), banned, True, False) == []
    pragma = "the pragma baseline changed: add the pragma-change label and a 'Pragma change: <reason>' line"
    assert pragma in pc.check_body(pr(GOOD), {}, True, True)
    assert pragma in pc.check_body(pr(GOOD + "\nPragma change: platform branch\n"), {}, True, False)
    assert pc.check_body(pr(GOOD + "\nPragma change: platform branch\n"), {}, True, True) == []


@pytest.mark.planted(criterion=8)
def test_planted_template_and_claude_md_drift(copy: Path) -> None:
    write(copy, ".github/PULL_REQUEST_TEMPLATE/quick.md", "## Objective\n\n## Known limits\n")
    assert s.check_pr_templates(copy) == [".github/PULL_REQUEST_TEMPLATE/quick.md: must have the sections Objective, "
                                          "What shipped, Results, Verified, Known limits, in order"]  # fmt: skip
    edit(copy, "CLAUDE.md", "Enforced by: `tests/standards/test_c8_pr_style.py`", "Enforced by: `tests/gone.py`")
    edit(copy, "CLAUDE.md", "Enforced by: `tests/standards/test_c7_vendor.py`",
         "Enforced by: `tests/standards/test_c6_audit_liveness.py`")  # fmt: skip
    edit(copy, "CLAUDE.md", "### 5. ", "### Five. ")
    assert s.check_claude_md(copy) == [
        "CLAUDE.md: criteria listed [1, 2, 3, 4, 6, 7, 8], want 1 to 8, each with an 'Enforced by:' line",
        "CLAUDE.md: criterion 7 names tests/standards/test_c6_audit_liveness.py, which has none of its planted tests",
        "CLAUDE.md: criterion 8 names tests/gone.py, which does not exist"]
    (copy / "CLAUDE.md").unlink()
    assert s.check_claude_md(copy) == ["CLAUDE.md is missing"]


def test_the_ruleset_requires_the_standards_checks() -> None:
    rules: list[dict[str, Any]] = [{"type": "pull_request"}, {"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": c} for c in pc.REQUIRED_CHECKS[:-1]]}}]
    assert pc.check_ruleset(rules) == [f"main's ruleset must require the check '{pc.REQUIRED_CHECKS[-1]}'"]
    rules[1]["parameters"]["required_status_checks"].append({"context": pc.REQUIRED_CHECKS[-1]})
    assert pc.check_ruleset(rules) == []


class GitHub:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers

    def __call__(self, args: list[str]) -> str:
        for prefix, answer in self.answers.items():
            if args[0].startswith(prefix):
                return json.dumps(answer)
        raise gh_api.ApiError("no fake")


def run(mode: str, tmp_path: Path, event: dict[str, Any] | None = None, gh: GitHub | None = None,
        **env: str) -> tuple[int, list[str]]:  # fmt: skip
    path = tmp_path / "event.json"
    path.write_text(json.dumps(event or {}), encoding="utf-8")
    said: list[str] = []
    code = pc.main([mode], {"REPO": "o/r", "GITHUB_EVENT_PATH": str(path), "GTM_BANNED_DIGESTS_FILE":
                            str(tmp_path / "none"), **env}, gh or GitHub({}), lambda x: None, said.append)  # fmt: skip
    return code, said


def head(repo: str) -> dict[str, Any]:
    return {"repo": {"full_name": repo}}


def test_main_checks_the_body_from_the_event_file(tmp_path: Path) -> None:
    good = {"pull_request": pr(GOOD)}
    assert run("body", tmp_path, good) == (0, ["body: pass"])
    code, said = run("body", tmp_path, {"pull_request": pr("no shape")})
    assert code == 1 and said[0].startswith("::error title=body::") and said[-1] == "body: FAIL (2)"
    labelled = {"pull_request": pr(GOOD + "\nPragma change: needed\n", labels=[{"name": "pragma-change"}])}
    gh = GitHub({"repos/o/r/issues/7/events": [{"event": "labeled", "label": {"name": "pragma-change"},
                                                "actor": {"login": "owner"}}],
                 "repos/o/r/collaborators/owner/permission": {"permission": "write"}})  # fmt: skip
    assert run("body", tmp_path, labelled, gh, BASELINE_CHANGED="true") == (0, ["body: pass"])


def test_main_checks_the_ruleset_and_fails_closed(tmp_path: Path) -> None:
    gh = GitHub({"repos/o/r/rules/branches/main": [{"type": "required_status_checks", "parameters": {
        "required_status_checks": [{"context": c} for c in pc.REQUIRED_CHECKS]}}]})
    assert run("ruleset", tmp_path, gh=gh) == (0, ["ruleset: pass"])
    code, said = run("ruleset", tmp_path)
    assert code == 1 and said[0] == "::error title=ruleset::GitHub read failed twice: repos/o/r/rules/branches/main; " \
                                    "re-run this check"


@pytest.mark.parametrize(("base", "labels", "permission", "out"), [
    ("o/r", [{"name": "fixes-vendor-digest"}], "admin", []),
    ("fork/r", [{"name": "fixes-vendor-digest"}], "admin", ["GTM_VENDOR_GATE_WAIVED=fork"]),
    ("fork/r", [{"name": "fixes-vendor-digest"}], "read", []),
    ("fork/r", [], "admin", []),
])  # fmt: skip
def test_the_vendor_waiver_is_only_for_a_writer_labelled_fork(tmp_path: Path, base: str, labels: list[Any],
                                                               permission: str, out: list[str]) -> None:  # fmt: skip
    event = {"pull_request": pr(GOOD, labels=labels, head=head(base), base=head("o/r"))}
    gh = GitHub({"repos/o/r/issues/7/events": [{"event": "labeled", "label": {"name": "fixes-vendor-digest"},
                                                "actor": {"login": "x"}}],
                 "repos/o/r/collaborators/x/permission": {"permission": permission}})  # fmt: skip
    assert run("waiver", tmp_path, event, gh) == (0, out)


def test_an_unknown_mode_is_a_usage_error(tmp_path: Path) -> None:
    assert run("other", tmp_path, {"pull_request": pr(GOOD)}) == (2, ["usage: pr_checks.py body|ruleset|waiver "
                                                                     "(got 'other')"])  # fmt: skip


def test_a_waiver_read_failure_logs_to_stderr_not_the_env_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    event = {"pull_request": pr(GOOD, labels=[{"name": "fixes-vendor-digest"}], head=head("fork/r"),
                                base=head("o/r"))}  # fmt: skip
    assert run("waiver", tmp_path, event) == (1, [])  # nothing reaches $GITHUB_ENV
    assert "::error title=waiver::GitHub read failed twice" in capsys.readouterr().err


def test_label_events_are_read_page_by_page_and_fail_closed_past_the_cap() -> None:
    filler = [{"event": "commented"}] * 100
    labeled = [{"event": "labeled", "label": {"name": "fixes-audit"}, "actor": {"login": "x"}}]

    def pages(last: int) -> gh_api.Runner:
        def answer(args: list[str]) -> str:
            if "/permission" in args[0]:
                return json.dumps({"permission": "write"})
            page = int(args[0].rsplit("page=", 1)[1])
            return json.dumps(filler if page < last else labeled)
        return answer

    assert gh_api.label_trusted("o/r", 7, "fixes-audit", ["fixes-audit"], pages(3), lambda s: None)
    assert not gh_api.label_trusted("o/r", 7, "fixes-audit", ["fixes-audit"], pages(gh_api.MAX_PAGES + 1),
                                    lambda s: None)  # fmt: skip
