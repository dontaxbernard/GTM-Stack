"""Audit the hash-pinned dependencies for known vulnerabilities. Run by `make lint` (so every PR) and the daily audit.

pip-audit's version and its advisory source are pinned here so two runs on the same day agree. A flagged advisory
fails the run. A false positive goes in security/pip-audit-allowlist.toml with a reason and an expiry date at most
90 days out; an expired or incomplete entry also fails the run, so nothing stays waved through by accident.
"""

from __future__ import annotations

# Bandit B404/B603: pip-audit runs from a fixed argument list (sys.executable, our own paths), never a shell.
import subprocess  # nosec B404
import sys
import tomllib
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, timedelta
from importlib import metadata
from pathlib import Path

PIP_AUDIT_VERSION = "2.10.1"
# shortcut: PyPI's feed can miss advisories OSV has, and OSV is blocked only by the cloud dev proxy; switch to "osv"
# once that proxy allows api.osv.dev. The feed is live, so a new disclosure can turn any PR red until it is triaged.
# shortcut: audits requirements.txt only, not the engine (installed from git with --no-deps, no PyPI advisories);
# audit the engine's own requirements when its constraint file is reachable here.
# shortcut: needs network, so `make lint`/`make test` fail offline; split it out if offline runs are ever needed.
SERVICE = "pypi"
MAX_ALLOW = timedelta(days=90)
ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
ALLOWLIST = ROOT / "security" / "pip-audit-allowlist.toml"


def allowed_ids(path: Path, today: date) -> list[str]:
    """Advisory ids to ignore. Raises ValueError for any entry that is incomplete, duplicated or expired."""
    entries = tomllib.loads(path.read_text(encoding="utf-8")).get("ignore", [])
    if not isinstance(entries, list):
        raise ValueError("allowlist: `ignore` must be a list of [[ignore]] tables")
    ids: list[str] = []
    for n, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or set(entry) != {"id", "reason", "expires"}:
            raise ValueError(f"allowlist entry {n}: needs exactly id, reason and expires")
        vuln, reason, expires = entry["id"], entry["reason"], entry["expires"]
        if not isinstance(vuln, str) or not vuln.strip() or vuln in ids:
            raise ValueError(f"allowlist entry {n}: id must be a unique advisory id")
        if not isinstance(reason, str) or len(reason.strip()) < 10:
            raise ValueError(f"allowlist entry {n} ({vuln}): give a reason of at least 10 characters")
        if type(expires) is not date:
            raise ValueError(f"allowlist entry {n} ({vuln}): expires must be a date like 2027-01-31")
        if expires < today:
            raise ValueError(f"allowlist entry {n} ({vuln}): expired {expires}; re-triage it or remove it")
        if expires > today + MAX_ALLOW:
            raise ValueError(f"allowlist entry {n} ({vuln}): expires more than 90 days out")
        ids.append(vuln)
    return ids


def command(ignore: Sequence[str], requirements: Path = REQUIREMENTS) -> list[str]:
    cmd = [sys.executable, "-m", "pip_audit", "-r", str(requirements), "--require-hashes", "--disable-pip",
           "--strict", "--vulnerability-service", SERVICE, "--progress-spinner", "off"]  # fmt: skip
    for vuln in ignore:
        cmd += ["--ignore-vuln", vuln]
    return cmd


def main(
    today: date | None = None,
    allowlist: Path = ALLOWLIST,
    run: Callable[[list[str]], int] = lambda cmd: subprocess.run(cmd, check=False).returncode,  # nosec B603
) -> int:
    try:
        installed = metadata.version("pip-audit")
    except metadata.PackageNotFoundError:
        installed = "none"
    if installed != PIP_AUDIT_VERSION:
        print(f"pip-audit {installed} installed, {PIP_AUDIT_VERSION} pinned: reinstall requirements.txt")
        return 1
    try:
        ignore = allowed_ids(allowlist, today or datetime.now(UTC).date())
    except (OSError, ValueError, tomllib.TOMLDecodeError) as e:
        print(f"dependency audit refused: {e}")
        return 1
    print(f"pip-audit {PIP_AUDIT_VERSION}, advisories from {SERVICE}, {len(ignore)} allowlisted")
    code = run(command(ignore))
    if code:
        print("a dependency has a known vulnerability: upgrade it, or allowlist a false positive with a reason")
    return code


if __name__ == "__main__":
    sys.exit(main())
