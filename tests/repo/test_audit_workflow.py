"""The scheduled audit workflow: it parses as YAML (GitHub silently ignores a file that does not), and it is
read-only, has no secrets and uses the same pinned Actions as CI. Plus: CI runs each build's gate by name."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
AUDIT = (ROOT / ".github/workflows/audit.yml").read_text(encoding="utf-8")
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def pins(text: str) -> set[str]:
    return set(re.findall(r"uses: (\S+@[0-9a-f]{40})", text))


def test_parses_as_yaml_with_both_triggers_and_one_job() -> None:
    doc = yaml.safe_load(AUDIT)
    triggers = doc[True]  # YAML 1.1 reads the bare key `on` as True
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "17 14 * * *"}]
    assert doc["permissions"] == {"contents": "read"} and list(doc["jobs"]) == ["audit"]
    runs = [step["run"] for step in doc["jobs"]["audit"]["steps"] if "run" in step]
    assert runs[0] == 'make audit PY=python AUDIT_ARGS="--seed $(date -u +%Y%m%d)"'
    assert runs[1:3] == ["python -m pip install --require-hashes --no-deps -r requirements.txt",
                         "make deps-audit PY=python"]  # fmt: skip
    assert runs[3] == 'python scripts/summary_gate.py out/scorecard.md >> "$GITHUB_STEP_SUMMARY"'
    assert all(s.get("if") == "always()" for s in doc["jobs"]["audit"]["steps"][3:])  # a red step hides no other
    assert isinstance(yaml.safe_load(CI)[True], dict)  # the same check on the workflow that already works


def test_runs_daily_and_by_hand() -> None:
    assert re.search(r'^  schedule:\n    - cron: "17 14 \* \* \*"', AUDIT, re.M)
    assert "\n  workflow_dispatch:\n" in AUDIT


def test_is_read_only_with_no_secrets() -> None:
    block = AUDIT.split("permissions:", 1)[1].split("\n\n", 1)[0]
    assert block.strip() == "contents: read" and AUDIT.count("permissions:") == 1
    assert "secrets." not in AUDIT and "token:" not in AUDIT
    assert "persist-credentials: false" in AUDIT
    assert "pull_request" not in AUDIT and "inputs:" not in AUDIT  # nothing outside can steer it


def test_uses_only_the_actions_ci_already_pins() -> None:
    used = re.findall(r"uses: (\S+)", AUDIT)
    assert used and set(used) == pins(AUDIT) and pins(AUDIT) <= pins(CI)


def test_audits_a_date_seed_and_always_writes_the_summary() -> None:
    assert 'make audit PY=python AUDIT_ARGS="--seed $(date -u +%Y%m%d)"' in AUDIT
    summary = AUDIT.split("summary page", 1)[1]
    assert "if: always()" in summary
    assert 'python scripts/summary_gate.py out/scorecard.md >> "$GITHUB_STEP_SUMMARY"' in summary
    assert "cat out/scorecard.md" not in AUDIT  # never straight onto the page


def test_makefile_audit_passes_the_extra_args() -> None:
    assert "--only audit $(AUDIT_ARGS)" in (ROOT / "Makefile").read_text(encoding="utf-8")


def test_ci_runs_each_build_gate_by_name_before_the_full_demo() -> None:
    steps = yaml.safe_load(CI)["jobs"]["test"]["steps"]
    runs = [step["run"] for step in steps if "run" in step]
    gates = [f"make {g} PY=python" for g in ("audit", "outbound", "reliability", "eval", "inbound")]
    assert all(g in runs for g in gates) and runs[-1] == "make demo PY=python"
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    for target in ("outbound", "reliability", "eval", "inbound"):  # audit's target is checked above
        assert f"\n{target}:\n\t$(PY) -m gtm_stack.cli.demo --out out --only {target}" in makefile
