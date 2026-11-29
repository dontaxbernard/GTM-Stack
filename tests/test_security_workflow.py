"""The security workflow: gitleaks over the full history (any finding fails) and an OpenSSF Scorecard report. It
parses as YAML, is read-only, and runs only pinned, checksum-checked binaries and Actions CI already pins."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TEXT = (ROOT / ".github/workflows/security.yml").read_text(encoding="utf-8")
CI = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
DOC = yaml.safe_load(TEXT)


def runs(job: str) -> list[str]:
    return [step["run"] for step in DOC["jobs"][job]["steps"] if "run" in step]


def test_runs_on_prs_main_weekly_and_by_hand() -> None:
    triggers = DOC[True]  # YAML 1.1 reads the bare key `on` as True
    assert set(triggers) == {"push", "pull_request", "schedule", "workflow_dispatch"}
    assert triggers["push"] == {"branches": ["main"]} and triggers["schedule"] == [{"cron": "41 14 * * 1"}]
    assert set(DOC["jobs"]) == {"secrets", "scorecard"}


def test_is_read_only_and_never_holds_a_secret() -> None:
    assert DOC["permissions"] == {"contents": "read"}
    assert DOC["jobs"]["secrets"].get("permissions") is None
    assert set(DOC["jobs"]["scorecard"]["permissions"].values()) == {"read"}
    assert "secrets." not in TEXT and "write" not in TEXT
    assert TEXT.count("${{ github.token }}") == 1  # only Scorecard's read-only API calls get the token


def test_uses_only_actions_ci_already_pins() -> None:
    used = re.findall(r"\buses: (\S+)", TEXT)  # \b: not the `statuses:` permission
    pinned = set(re.findall(r"uses: (\S+@[0-9a-f]{40})", CI))
    assert used and set(used) <= pinned


def test_each_binary_is_version_pinned_and_checksum_checked_before_it_runs() -> None:
    for job, tool in (("secrets", "GITLEAKS"), ("scorecard", "SCORECARD")):
        env = DOC["jobs"][job]["env"]
        assert re.fullmatch(r"\d+\.\d+\.\d+", env[f"{tool}_VERSION"])
        assert re.fullmatch(r"[0-9a-f]{64}", env[f"{tool}_SHA256"])
        install = runs(job)[0]
        assert f'echo "${{{tool}_SHA256}}  ' in install and "| sha256sum -c -" in install
        assert install.index("sha256sum -c") < install.index("tar xzf")  # nothing unpacked before the check
        assert "curl -sSfL" in install  # a failed download fails the step


def test_gitleaks_reads_the_whole_history_and_fails_on_any_finding() -> None:
    checkout = DOC["jobs"]["secrets"]["steps"][0]
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    scan = runs("secrets")[1]
    assert '--log-opts="--all"' in scan and "--exit-code 1" in scan and "--redact" in scan


def test_scorecard_reports_to_the_summary_page() -> None:
    score = runs("scorecard")[1]
    assert './scorecard --repo="github.com/${REPO}" --format=json > scorecard.json' in score
    assert '>> "$GITHUB_STEP_SUMMARY"' in score
