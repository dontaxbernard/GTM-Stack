"""The security workflows: gitleaks over the full history (any finding fails), CodeQL code scanning, and the
OpenSSF Scorecard Action. Each parses as YAML, starts read-only, and grants a write only to the job that needs it.
Every workflow uses only known Actions, each pinned to a full commit with its release tag beside it, and the same
Action at the same commit everywhere, so a Dependabot bump that moves them together passes and a stray pin fails.
It doesn't check that a commit is the one its tag names. The owner checks that on each Dependabot pull request,
from its compare links."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
TEXT = {name: (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8") for name in ("security", "codeql", "scorecard")}
DOC: dict[str, Any] = {name: yaml.safe_load(text) for name, text in TEXT.items()}
ALL = {p.stem: p.read_text(encoding="utf-8") for p in sorted(WORKFLOWS.glob("*.yml"))}
# The only Actions any workflow may use. A new one needs the owner's approval before it is added here.
KNOWN = {"actions/checkout", "actions/setup-python", "github/codeql-action/init", "github/codeql-action/analyze",
         "github/codeql-action/upload-sarif", "ossf/scorecard-action"}  # fmt: skip
PIN = re.compile(r"^\s*(?:- )?uses: (\S+)@([0-9a-f]{40}) # (v\d+\.\d+\.\d+)$", re.M)


def steps(name: str, job: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = DOC[name]["jobs"][job]["steps"]  # typed for mypy
    return found


@pytest.mark.parametrize("name", list(ALL))
def test_every_action_is_known_and_pinned_to_a_commit_with_its_tag(name: str) -> None:
    used = PIN.findall(ALL[name])
    local = ALL[name].count("uses: ./.github/workflows/")  # a reusable workflow in this repo, pinned by the PR itself
    assert len(used) == ALL[name].count("uses: ") - local  # no uses: line without a full commit and a tag comment
    assert {action for action, _, _ in used} <= KNOWN


def test_each_action_is_at_one_commit_across_every_workflow() -> None:
    pins: dict[str, set[tuple[str, str]]] = {}
    for text in ALL.values():
        for action, sha, tag in PIN.findall(text):
            pins.setdefault("/".join(action.split("/")[:2]), set()).add((sha, tag))
    assert pins and all(len(found) == 1 for found in pins.values()), pins


@pytest.mark.parametrize("name", list(TEXT))
def test_security_workflows_need_no_stored_secret(name: str) -> None:
    assert "secrets." not in TEXT[name]


@pytest.mark.parametrize("name", list(TEXT))
def test_each_checkout_leaves_no_credentials_behind(name: str) -> None:
    checkouts = [s for job in DOC[name]["jobs"] for s in steps(name, job) if "checkout@" in s.get("uses", "")]
    assert checkouts and all(s["with"]["persist-credentials"] is False for s in checkouts)


def test_starts_read_only_and_writes_only_where_needed() -> None:
    for name in TEXT:
        assert DOC[name]["permissions"] == {"contents": "read"}
    assert "write" not in TEXT["security"]
    assert DOC["codeql"]["jobs"]["analyze"]["permissions"] == {"contents": "read", "security-events": "write"}
    assert DOC["scorecard"]["jobs"]["analysis"]["permissions"] == {
        "contents": "read", "security-events": "write", "id-token": "write"}  # fmt: skip


def test_secret_scan_and_codeql_are_pr_checks_and_scorecard_runs_on_main() -> None:
    for name in ("security", "codeql"):
        assert set(DOC[name][True]) == {"push", "pull_request", "schedule", "workflow_dispatch"}  # `on` reads as True
        assert DOC[name][True]["push"] == {"branches": ["main"]}
    scorecard = DOC["scorecard"][True]
    assert set(scorecard) == {"push", "schedule", "branch_protection_rule", "workflow_dispatch"}
    assert scorecard["push"] == {"branches": ["main"]}  # the Action scores the default branch only


def test_codeql_cancels_only_superseded_pr_runs() -> None:
    assert DOC["codeql"]["concurrency"]["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


def test_gitleaks_is_checksum_checked_reads_the_whole_history_and_fails_on_any_finding() -> None:
    env = DOC["security"]["jobs"]["secrets"]["env"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", env["GITLEAKS_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", env["GITLEAKS_SHA256"])
    checkout, install, scan = steps("security", "secrets")
    assert checkout["with"]["fetch-depth"] == 0
    run = install["run"]
    assert "| sha256sum -c -" in run and run.index("sha256sum -c") < run.index("tar xzf")  # check before unpacking
    assert "curl -sSfL" in run  # a failed download fails the step
    assert '--log-opts="--all"' in scan["run"] and "--exit-code 1" in scan["run"] and "--redact" in scan["run"]
    assert list(DOC["security"]["jobs"]) == ["secrets"]


def test_codeql_scans_python_and_the_workflows_with_the_extended_queries() -> None:
    job = DOC["codeql"]["jobs"]["analyze"]
    assert job["strategy"]["matrix"]["language"] == ["python", "actions"]
    _, init, analyze = job["steps"]
    assert init["uses"].startswith("github/codeql-action/init@")
    assert init["with"] == {"languages": "${{ matrix.language }}", "build-mode": "none", "queries": "security-extended"}
    assert analyze["uses"].startswith("github/codeql-action/analyze@")
    assert analyze["with"] == {"category": "/language:${{ matrix.language }}"}


def test_scorecard_publishes_and_uploads_its_results() -> None:
    _, score, upload = steps("scorecard", "analysis")
    assert score["uses"].startswith("ossf/scorecard-action@")
    assert score["with"] == {"results_file": "results.sarif", "results_format": "sarif", "publish_results": True}
    assert upload["uses"].startswith("github/codeql-action/upload-sarif@")
    assert upload["with"] == {"sarif_file": "results.sarif", "category": "scorecard"}
    # publish_results refuses workflow-level env or defaults, and any run: step in the job.
    assert "env" not in DOC["scorecard"] and "defaults" not in DOC["scorecard"]
    assert not any("run" in s for s in steps("scorecard", "analysis"))
