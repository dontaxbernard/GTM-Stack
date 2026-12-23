"""Release on merge, the pull request template and the code owners: what docs/delivery.md promises."""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
TEXT = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
DOC: dict[Any, Any] = yaml.safe_load(TEXT)


def test_release_runs_only_after_ci_passes_on_a_push_to_main() -> None:
    trigger = DOC[True]  # YAML reads the key `on` as True
    assert trigger == {"workflow_run": {"workflows": ["ci"], "types": ["completed"], "branches": ["main"]}}
    job = DOC["jobs"]["release"]
    want = ("github.event.workflow_run.conclusion == 'success' && github.event.workflow_run.event == 'push' && "
            "github.event.workflow_run.head_repository.full_name == github.repository")
    assert " ".join(job["if"].split()) == want
    assert DOC["concurrency"] == {"group": "release", "cancel-in-progress": False}


def test_release_builds_the_tested_commit_without_running_it_and_writes_only_releases() -> None:
    job = DOC["jobs"]["release"]
    assert DOC["permissions"] == {"contents": "read"} and job["permissions"] == {"contents": "write"}
    assert job["env"]["SHA"] == "${{ github.event.workflow_run.head_sha }}"
    run = "\n".join(s["run"] for s in job["steps"])
    assert 'compare/$SHA...main' in run and "is not on main" in run
    assert "tarball/$SHA" in run and "sha256sum" in run and "commits/$SHA" in run
    assert '--target "$SHA"' in run and 'gh release view "$TAG"' in run and "already released" in run
    assert "date -u" not in run  # the commit's date: a re-run makes no new tag
    assert "secrets." not in TEXT and "pull_request" not in TEXT


def test_release_notes_list_the_merged_pull_requests_since_the_previous_release() -> None:
    run = "\n".join(s["run"] for s in DOC["jobs"]["release"]["steps"])
    assert 'compare/$c...$SHA' in run and 'select(.status == "ahead")' in run  # the closest earlier release
    assert "select(.parents | length > 1)" in run and "## What changed" in run and "--notes-file notes.md" in run


def test_nothing_is_checked_out_or_run_from_the_commit() -> None:
    assert "uses:" not in TEXT and "checkout" not in TEXT.replace("checked out", "")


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


def test_dependabot_groups_weekly_updates_for_python_and_actions() -> None:
    config = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text(encoding="utf-8"))
    assert config["version"] == 2
    assert {u["package-ecosystem"]: u["schedule"]["interval"] for u in config["updates"]} == {
        "pip": "weekly", "github-actions": "weekly"}  # fmt: skip
    assert all(u["groups"] and u["open-pull-requests-limit"] <= 2 for u in config["updates"])


def test_coderabbit_reviews_with_the_repo_rules_and_never_approves() -> None:
    config = yaml.safe_load((ROOT / ".coderabbit.yaml").read_text(encoding="utf-8"))
    reviews = config["reviews"]
    assert reviews["auto_review"]["enabled"] is True and reviews["request_changes_workflow"] is False
    rules = " ".join(p["instructions"] for p in reviews["path_instructions"])
    for rule in ("person's yes", "SHA-256 hashes", "scoped by tenant", "100% line and branch", "pinned to a full commit"):
        assert rule in rules


def test_the_docs_install_before_the_first_import_and_never_bypass_the_environment() -> None:
    # The import needs a pinned package, so a bare `PY=python3` fails on a clean machine.
    for name, heading in (("README.md", "## Connect your CRM"), ("docs/runbook.md", "## 2. Run an import")):
        doc = (ROOT / name).read_text(encoding="utf-8")
        section = doc.split(heading, 1)[1]
        assert "PY=" not in doc and section.index("make setup-crm") < section.index("make crm-import CRM=")


def test_reading_a_crm_needs_only_what_setup_crm_installs() -> None:
    code = ("import sys; before = set(sys.modules); import gtm_stack.cli.crm_sync, gtm_stack.cli.data_ops; "
            "print(*{m.split('.')[0] for m in set(sys.modules) - before} - set(sys.stdlib_module_names) - {'gtm_stack'})")  # fmt: skip
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": str(ROOT / "src")})  # fmt: skip
    assert {m for m in out.stdout.split() if not m.startswith("_")} <= {"email_validator", "idna", "dns"}
