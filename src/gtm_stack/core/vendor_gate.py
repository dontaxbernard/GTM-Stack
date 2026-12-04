"""The vendor-name gate's configuration, and a startup check that refuses a live run while it is only a placeholder.

The gate's banned names are SHA-256 digests kept outside the repo: `GTM_BANNED_DIGESTS` (a GitHub Actions secret in
CI) or the file named by `GTM_BANNED_DIGESTS_FILE` (default `~/.config/gtm/banned-digests`), one `<sha256>:<length>`
per line or comma-separated. No email vendor is onboarded yet, so the CI secret holds only a placeholder digest:
the gate is "not yet configured", and every outside system is a mock. Setting `GTM_SENDING_MODE=live` claims a real
vendor, and `require_ready` then refuses to start until a real digest replaces the placeholder.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Mapping
from pathlib import Path

# sha256 of the 10-letter stand-in word put in the CI secret until a real vendor is onboarded.
PLACEHOLDER = "d73961cb9e817517dafc14e424b8823f0eeae0d22204a4543894dd536242a825"
DIGEST_RE = re.compile(r"^([0-9a-f]{64}):([1-9][0-9]?)$")
MODES = ("mock", "live")
# shortcut: only cli/demo.py calls require_ready, because nothing sends yet; a real sender must call it too.
# shortcut: any well-formed digest other than the placeholder counts as configured (it cannot be checked against a
# name the repo never holds); the neutrality test in CI is what proves the digest matches nothing in the repo.


class VendorNotConfigured(RuntimeError):
    """A live run was asked for while the vendor-name gate holds no real digest."""


def load_banned(env: Mapping[str, str] | None = None) -> dict[str, int]:
    """sha256(lowercase name) -> length, from GTM_BANNED_DIGESTS or GTM_BANNED_DIGESTS_FILE."""
    env = os.environ if env is None else env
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


RUN = re.compile(r"[a-z0-9]+")


def hits(text: str, banned: Mapping[str, int]) -> list[str]:
    """Each lowercase letter-and-digit run in `text` that contains a banned name (truncated), including a name
    inside a longer run such as a domain or an identifier. Names themselves never appear here, only digests."""
    lengths = sorted(set(banned.values()))
    found: list[str] = []
    for run in RUN.findall(text.lower()):
        for n in lengths:
            if any(banned.get(hashlib.sha256(run[i : i + n].encode()).hexdigest()) == n
                   for i in range(len(run) - n + 1)):  # fmt: skip
                found.append(run[:40])
                break
    return found


def waived(env: Mapping[str, str] | None = None) -> bool:
    """CI sets GTM_VENDOR_GATE_WAIVED=fork only for a pull request from a fork that a maintainer labelled
    fixes-vendor-digest: forks can't read the secret. The push to main after merge runs the full check."""
    return (os.environ if env is None else env).get("GTM_VENDOR_GATE_WAIVED") == "fork"


def status(banned: Mapping[str, int]) -> str:
    """`unset`, `placeholder` (not yet configured) or `configured` (at least one real digest)."""
    if not banned:
        return "unset"
    return "placeholder" if set(banned) == {PLACEHOLDER} else "configured"


def require_ready(env: Mapping[str, str] | None = None) -> str:
    """The sending mode. Raises VendorNotConfigured when it is live and the gate has no real digest."""
    env = os.environ if env is None else env
    mode = env.get("GTM_SENDING_MODE", "mock")
    if mode not in MODES:
        raise VendorNotConfigured(f"GTM_SENDING_MODE must be mock or live, not {mode!r}")
    if mode == "live":
        try:
            state = status(load_banned(env))
        except ValueError as e:
            raise VendorNotConfigured(f"live sending refused: the vendor-name gate is unreadable ({e})") from e
        if state != "configured":
            raise VendorNotConfigured(
                f"live sending refused: the vendor-name gate is {state} (not yet configured). Put the real "
                "vendor's digest in GTM_BANNED_DIGESTS before any live run."
            )
    return mode
