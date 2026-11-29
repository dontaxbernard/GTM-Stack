"""This repo names no vendor (same gate as the engine): a regression gate over every tracked file's path and content.

Banned names are SHA-256 digests of their lowercase letters, kept outside the repository so the repo
carries no trace of them, not even a digest: the `GTM_BANNED_DIGESTS` environment variable (a GitHub
Actions secret in CI) or the file named by `GTM_BANNED_DIGESTS_FILE` (default
`~/.config/gtm/banned-digests`), one `<sha256>:<length>` per line or comma-separated. In CI the gate
fails when no digest is configured; locally it is skipped.

Every lowercase alphanumeric run in a path or file is checked, including names embedded in longer runs
(for example inside a domain, an identifier or an environment variable).
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

DIGEST_RE = re.compile(r"^([0-9a-f]{64}):([1-9][0-9]?)$")


def load_banned(env: dict[str, str] | None = None) -> dict[str, int]:
    """sha256(lowercase name) -> length, from GTM_BANNED_DIGESTS or GTM_BANNED_DIGESTS_FILE."""
    env = dict(os.environ) if env is None else env
    raw = env.get("GTM_BANNED_DIGESTS", "")
    path = Path(env.get("GTM_BANNED_DIGESTS_FILE", "~/.config/gtm/banned-digests")).expanduser()
    if not raw.strip() and path.is_file():
        raw = path.read_text(encoding="utf-8")
    out: dict[str, int] = {}
    for item in re.split(r"[\s,]+", raw.strip().lower()):
        if not item:
            continue
        m = DIGEST_RE.match(item)
        if not m:
            raise ValueError("banned digests must be <sha256>:<length>")
        out[m.group(1)] = int(m.group(2))
    return out


BANNED: dict[str, int] = load_banned()
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache", "node_modules"}
RUN = re.compile(r"[a-z0-9]+")


def tracked_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, check=True, text=True
        ).stdout
        return [REPO / p for p in out.split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        return [p for p in REPO.rglob("*") if p.is_file() and not SKIP_DIRS.intersection(p.relative_to(REPO).parts)]


def banned_hits(text: str) -> Iterator[str]:
    """Positions-free report: yields the matching run (truncated) for each banned name found in `text`."""
    lengths = sorted(set(BANNED.values()))
    for run in RUN.findall(text.lower()):
        for n in lengths:
            for i in range(len(run) - n + 1):
                if BANNED.get(hashlib.sha256(run[i : i + n].encode()).hexdigest()) == n:
                    yield run[:40]
                    break


def test_gate_detects_a_banned_name() -> None:
    # Neutral wording passes; a stand-in banned name is caught alone, inside a domain and inside an identifier.
    assert list(banned_hits("Sending tool, campaign metrics, GTM_SENDING_KEY")) == []
    fake = "zzzzzzzzz"
    BANNED[hashlib.sha256(fake.encode()).hexdigest()] = len(fake)
    try:
        assert list(banned_hits("https://api.ZZZZZZZZZ.example/v2")) == ["zzzzzzzzz"]
        assert list(banned_hits("GTM_XZZZZZZZZZX_KEY")) == ["xzzzzzzzzzx"]
    finally:
        del BANNED[hashlib.sha256(fake.encode()).hexdigest()]


def test_digest_configuration(tmp_path: Path) -> None:
    digest = hashlib.sha256(b"zzzzzzzzz").hexdigest()
    assert load_banned({"GTM_BANNED_DIGESTS": f"{digest}:9"}) == {digest: 9}
    listed = tmp_path / "banned"
    listed.write_text(f"# none\n{digest}:9\n".replace("# none\n", ""))
    assert load_banned({"GTM_BANNED_DIGESTS_FILE": str(listed)}) == {digest: 9}
    assert load_banned({"GTM_BANNED_DIGESTS_FILE": str(tmp_path / "missing")}) == {}
    with pytest.raises(ValueError):
        load_banned({"GTM_BANNED_DIGESTS": "not-a-digest"})


def test_no_tracked_path_or_file_names_a_banned_vendor() -> None:
    if not BANNED:
        if os.environ.get("CI"):
            pytest.fail("the vendor-name gate has no digests: set the GTM_BANNED_DIGESTS secret for CI")
        pytest.skip("no banned digests configured locally (GTM_BANNED_DIGESTS or ~/.config/gtm/banned-digests)")
    offenders: list[str] = []
    for path in tracked_files():
        rel = path.relative_to(REPO).as_posix()
        if any(banned_hits(rel)):
            offenders.append(f"path: {rel}")
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            text = path.read_bytes().decode("latin-1")
        if any(banned_hits(text)):
            offenders.append(f"content: {rel}")
    assert offenders == [], "vendor-neutral repo: remove the vendor name from " + ", ".join(offenders)
