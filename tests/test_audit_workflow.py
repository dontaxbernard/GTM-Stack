"""The scheduled audit workflow, read as text (no YAML library): read-only, no secrets, same pinned Actions."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AUDIT = (ROOT / ".github/workflows/audit.yml").read_text(encoding="utf-8")
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def pins(text: str) -> set[str]:
    return set(re.findall(r"uses: (\S+@[0-9a-f]{40})", text))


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
    assert 'cat out/scorecard.md >> "$GITHUB_STEP_SUMMARY" || echo' in summary


def test_makefile_audit_passes_the_extra_args() -> None:
    assert "--only audit $(AUDIT_ARGS)" in (ROOT / "Makefile").read_text(encoding="utf-8")
