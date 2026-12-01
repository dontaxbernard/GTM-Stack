"""Release on merge, the pull request template and the code owners: what docs/delivery.md promises."""

import re
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
TEXT = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
DOC: dict[Any, Any] = yaml.safe_load(TEXT)
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"


def test_release_runs_only_after_ci_passes_on_a_push_to_main() -> None:
    trigger = DOC[True]  # YAML reads the key `on` as True
    assert trigger == {"workflow_run": {"workflows": ["ci"], "types": ["completed"], "branches": ["main"]}}
    job = DOC["jobs"]["release"]
    assert job["if"] == "github.event.workflow_run.conclusion == 'success' && github.event.workflow_run.event == 'push'"
    assert DOC["concurrency"] == {"group": "release", "cancel-in-progress": False}


def test_release_builds_the_tested_commit_and_writes_only_releases() -> None:
    job = DOC["jobs"]["release"]
    assert DOC["permissions"] == {"contents": "read"} and job["permissions"] == {"contents": "write"}
    checkout = job["steps"][0]
    assert checkout["with"] == {"ref": "${{ github.event.workflow_run.head_sha }}", "persist-credentials": False}
    assert job["env"]["SHA"] == "${{ github.event.workflow_run.head_sha }}"
    run = "\n".join(s.get("run", "") for s in job["steps"])
    assert 'git archive --format=tar.gz' in run and '"$SHA"' in run and "sha256sum" in run
    assert '--target "$SHA"' in run and "already released" in run
    assert "secrets." not in TEXT and "pull_request" not in TEXT


def test_every_action_is_pinned_to_a_commit() -> None:
    used = re.findall(r"uses: (\S+)", TEXT)
    assert used == [CHECKOUT.split(" #")[0]] and CHECKOUT in TEXT
    assert CHECKOUT in (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_the_template_asks_for_results_verification_limits_and_safety() -> None:
    template = (ROOT / ".github/pull_request_template.md").read_text(encoding="utf-8")
    headings = re.findall(r"^## (.+)$", template, re.M)
    assert headings == ["Objective", "What shipped", "Results", "Verified", "Known limits", "Safety"]
    assert "100% line and branch coverage" in template and "hashes only" in template


def test_every_path_has_an_owner() -> None:
    lines = [ln for ln in (ROOT / ".github/CODEOWNERS").read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.startswith("#")]  # fmt: skip
    assert lines == ["* @dontabernard-crypto @dontaxbernard"]


def test_the_delivery_doc_names_every_workflow() -> None:
    doc = (ROOT / "docs/delivery.md").read_text(encoding="utf-8")
    for workflow in (ROOT / ".github/workflows").glob("*.yml"):
        assert f"`{workflow.stem}`" in doc, workflow.stem
