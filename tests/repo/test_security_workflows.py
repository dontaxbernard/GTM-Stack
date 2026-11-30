"""The security workflows: gitleaks over the full history (any finding fails), CodeQL code scanning, and the
OpenSSF Scorecard Action. Each parses as YAML, starts read-only, grants a write only to the job that needs it, and
uses only Actions pinned to the exact commits below (checked against their release tags when pinned)."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
TEXT = {name: (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8") for name in ("security", "codeql", "scorecard")}
DOC: dict[str, Any] = {name: yaml.safe_load(text) for name, text in TEXT.items()}
# Every Action these workflows may use: name -> (commit, release tag). Bump a pin here and in the workflow together.
PINS = {
    "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1"),
    "github/codeql-action/init": ("33d7b85da1a04171e211befe2c739303b9a4c066", "v4.39.3"),
    "github/codeql-action/analyze": ("33d7b85da1a04171e211befe2c739303b9a4c066", "v4.39.3"),
    "github/codeql-action/upload-sarif": ("33d7b85da1a04171e211befe2c739303b9a4c066", "v4.39.3"),
    "ossf/scorecard-action": ("fa7117db83c52d787ae5a89f350999701505d78e", "v2.5.0"),
}


def steps(name: str, job: str) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = DOC[name]["jobs"][job]["steps"]  # typed for mypy
    return found


@pytest.mark.parametrize("name", list(TEXT))
def test_every_action_is_one_of_the_known_pins_with_its_tag(name: str) -> None:
    used = re.findall(r"^\s*(?:- )?uses: (\S+)@(\S+) # (\S+)$", TEXT[name], re.M)
    assert used and len(used) == TEXT[name].count("uses: ")  # no uses: line without a pin and a tag comment
    assert all(PINS[action] == (sha, tag) for action, sha, tag in used)
    assert "secrets." not in TEXT[name]  # none of them needs a stored secret


def test_checkout_pin_matches_ci() -> None:
    sha, tag = PINS["actions/checkout"]
    assert f"actions/checkout@{sha} # {tag}" in (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")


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
