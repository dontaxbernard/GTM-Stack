"""The by-hand live CRM check: main only, in its own environment, read-only, secrets only in env, nothing
uploaded, inputs never pasted into a shell line, and only the pinned Actions CI already uses."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TEXT = (ROOT / ".github/workflows/crm-live-check.yml").read_text(encoding="utf-8")
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
DOC = yaml.safe_load(TEXT)
JOB = DOC["jobs"]["live"]


def pins(text: str) -> set[str]:
    return set(re.findall(r"uses: (\S+@[0-9a-f]{40})", text))


def test_runs_by_hand_from_main_in_its_own_environment() -> None:
    assert list(DOC[True]) == ["workflow_dispatch"]  # YAML 1.1 reads `on` as True
    assert DOC[True]["workflow_dispatch"]["inputs"]["crm"] == {
        "description": "Which CRM to read", "type": "choice", "options": ["hubspot", "salesforce"]}
    assert JOB["if"] == "github.ref == 'refs/heads/main'" and JOB["environment"] == "crm-live"
    assert DOC["permissions"] == {"contents": "read"} and "permissions" not in JOB and list(DOC["jobs"]) == ["live"]


def test_secrets_and_inputs_reach_the_shell_only_through_env() -> None:
    runs = [s["run"] for s in JOB["steps"] if "run" in s]
    assert runs == ["python -m pip install --require-hashes --no-deps -r requirements.txt",
                    'make crm-import PY=python CRM="$CRM"',
                    'make crm-sync PY=python CRM="$CRM" SYNC_ARGS="--out out/sync --mode full"\n'
                    'make crm-sync PY=python CRM="$CRM" SYNC_ARGS="--out out/sync --mode incremental"\n',
                    'python scripts/summary_gate.py "out/crm/$CRM/scorecard.md" >> "$GITHUB_STEP_SUMMARY"']
    assert all("${{" not in r for r in runs)
    secrets = re.findall(r"secrets\.(\w+)", TEXT)
    assert secrets == 2 * ["HUBSPOT_TOKEN", "SALESFORCE_INSTANCE_URL", "SALESFORCE_CLIENT_ID",
                           "SALESFORCE_CLIENT_SECRET", "SALESFORCE_ACCESS_TOKEN"]
    assert "set -x" not in TEXT and "persist-credentials: false" in TEXT


def test_uploads_and_caches_nothing_and_uses_only_ci_pins() -> None:
    used = re.findall(r"uses: (\S+)", TEXT)
    assert used and set(used) == pins(TEXT) and pins(TEXT) <= pins(CI)
    assert "upload-artifact" not in TEXT and "cache" not in TEXT
    assert JOB["steps"][-1]["if"] == "always()"
