"""This repo names no vendor (same gate as the engine): a regression gate over every tracked file's path and content.

Banned names are SHA-256 digests of their lowercase letters, kept outside the repository so the repo
carries no trace of them, not even a digest (the one digest in the repo is the placeholder's,
which names no one: see `gtm_guard.vendor_gate`): the `GTM_BANNED_DIGESTS` environment variable (a GitHub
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
from gtm_guard.vendor_gate import load_banned, status

REPO = Path(__file__).resolve().parent.parent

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


def test_no_tracked_path_or_file_names_a_banned_vendor() -> None:
    if not BANNED:
        if os.environ.get("CI"):
            pytest.fail("the vendor-name gate has no digests: set the GTM_BANNED_DIGESTS secret for CI")
        pytest.skip("no banned digests configured locally (GTM_BANNED_DIGESTS or ~/.config/gtm/banned-digests)")
    if status(BANNED) == "placeholder":
        # Shown as a skip, never a pass: a placeholder digest matches nothing real.
        pytest.skip("vendor-name gate not yet configured: placeholder digest only, so this checks nothing real")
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
