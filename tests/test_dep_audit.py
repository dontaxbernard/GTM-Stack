"""The dependency audit: pinned pip-audit and advisory source, and an allowlist that never waves anything through quietly."""

import subprocess
from collections.abc import Callable
from datetime import date
from importlib import metadata
from pathlib import Path
from typing import Any

import dep_audit
import pytest

TODAY = date(2026, 11, 29)
ROOT = Path(__file__).resolve().parent.parent


def allow(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "allow.toml"
    path.write_text(text, encoding="utf-8")
    return path


def entry(vuln: str = "GHSA-aaaa-bbbb-cccc", reason: str = "only the unused server mode", expires: str = "2027-01-31") -> str:
    return f'[[ignore]]\nid = "{vuln}"\nreason = "{reason}"\nexpires = {expires}\n'


def test_the_committed_allowlist_is_valid_and_empty() -> None:
    assert dep_audit.allowed_ids(dep_audit.ALLOWLIST, TODAY) == []


def test_valid_entries_become_ignore_flags(tmp_path: Path) -> None:
    path = allow(tmp_path, entry() + entry("PYSEC-2026-1", expires="2026-11-29"))
    ids = dep_audit.allowed_ids(path, TODAY)
    assert ids == ["GHSA-aaaa-bbbb-cccc", "PYSEC-2026-1"]  # an entry is still good on its expiry day
    assert dep_audit.command(ids)[-4:] == ["--ignore-vuln", "GHSA-aaaa-bbbb-cccc", "--ignore-vuln", "PYSEC-2026-1"]


@pytest.mark.parametrize(
    ("text", "error"),
    [
        ("ignore = 1\n", "must be a list"),
        ("ignore = [1]\n", "exactly id, reason and expires"),
        ('[[ignore]]\nid = "X-1"\nreason = "a long enough reason"\n', "exactly id, reason and expires"),
        (entry() + 'extra = "x"\n', "exactly id, reason and expires"),
        (entry(vuln=" "), "unique advisory id"),
        (entry() + entry(), "unique advisory id"),
        ('[[ignore]]\nid = 7\nreason = "a long enough reason"\nexpires = 2027-01-01\n', "unique advisory id"),
        (entry(reason="fp"), "reason of at least 10"),
        ('[[ignore]]\nid = "X-1"\nreason = 5\nexpires = 2027-01-01\n', "reason of at least 10"),
        (entry(expires='"2027-01-31"'), "must be a date"),
        (entry(expires="2027-01-31T00:00:00"), "must be a date"),
        (entry(expires="2026-11-28"), "expired 2026-11-28"),
        (entry(expires="2027-02-28"), "more than 90 days out"),
    ],
)
def test_bad_or_stale_entries_are_refused(tmp_path: Path, text: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        dep_audit.allowed_ids(allow(tmp_path, text), TODAY)


def test_command_pins_the_source_and_audits_without_installing() -> None:
    cmd = dep_audit.command([])
    assert cmd[1:4] == ["-m", "pip_audit", "-r"] and cmd[4] == str(ROOT / "requirements.txt")
    assert {"--require-hashes", "--disable-pip", "--strict"} <= set(cmd)
    assert cmd[cmd.index("--vulnerability-service") + 1] == "pypi"
    assert "--ignore-vuln" not in cmd


def test_main_runs_the_audit_and_passes_its_exit_code_through(tmp_path: Path) -> None:
    seen: list[list[str]] = []

    def run(code: int) -> Callable[[list[str]], int]:
        def fake(cmd: list[str]) -> int:
            seen.append(cmd)
            return code

        return fake

    good = allow(tmp_path, entry())
    assert dep_audit.main(TODAY, good, run(0)) == 0
    assert seen[-1][-2:] == ["--ignore-vuln", "GHSA-aaaa-bbbb-cccc"]
    assert dep_audit.main(TODAY, good, run(1)) == 1  # a flagged advisory blocks the merge


def test_main_refuses_before_auditing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    def never(cmd: list[str]) -> int:
        raise AssertionError("pip-audit must not run")

    assert dep_audit.main(TODAY, allow(tmp_path, entry(expires="2026-01-01")), never) == 1
    assert dep_audit.main(TODAY, allow(tmp_path, "not = [toml"), never) == 1
    assert dep_audit.main(TODAY, tmp_path / "missing.toml", never) == 1
    assert capsys.readouterr().out.count("dependency audit refused") == 3
    monkeypatch.setattr(metadata, "version", lambda name: "2.9.0")
    assert dep_audit.main(TODAY, dep_audit.ALLOWLIST, never) == 1

    def missing(name: str) -> str:
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(metadata, "version", missing)
    assert dep_audit.main(TODAY, dep_audit.ALLOWLIST, never) == 1
    assert "pip-audit none installed, 2.10.1 pinned" in capsys.readouterr().out


def test_default_runner_and_date(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], check: bool) -> subprocess.CompletedProcess[bytes]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert dep_audit.main() == 0 and calls[0][2] == "pip_audit"


def test_the_pins_agree() -> None:
    pin = f"pip-audit=={dep_audit.PIP_AUDIT_VERSION}"
    assert pin in (ROOT / "requirements.in").read_text(encoding="utf-8").splitlines()
    assert f"{pin} \\" in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert "dep_audit.py" in (ROOT / "Makefile").read_text(encoding="utf-8")
