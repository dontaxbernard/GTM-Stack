"""Criterion 7: no tracked path or file names a banned vendor, and in CI the check runs on a real digest."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest
import standards as s
from std_helpers import edit, write

from gtm_stack.core import vendor_gate as vg

ROOT = Path(__file__).resolve().parents[2]
FAKE = "zqplanted" + "vendorzq"  # in pieces, so this file does not name it
FAKE_DIGESTS = {hashlib.sha256(FAKE.encode()).hexdigest(): len(FAKE)}


def offenders(root: Path, banned: dict[str, int]) -> list[str]:
    out: list[str] = []
    for rel in s.tracked_files(root):
        if vg.hits(rel, banned):
            out.append(f"path: {rel}")
            continue
        path = root / rel
        if path.is_file():
            data = path.read_bytes()
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = data.decode("latin-1")
            if vg.hits(text, banned):
                out.append(f"content: {rel}")
    return out


def ready(env: dict[str, str]) -> str | None:
    """Why the scan can't count in CI, or None. Locally an unset or placeholder digest is allowed (and shown)."""
    try:
        state = vg.status(vg.load_banned(env))
    except ValueError as e:
        return f"the vendor-name digests are unreadable: {e}"
    if state == "configured" or not env.get("CI") or vg.waived(env):
        return None
    return f"the vendor-name gate is {state}: put the real digest in the GTM_BANNED_DIGESTS secret"


def test_no_tracked_path_or_file_names_a_banned_vendor() -> None:
    """In CI this fails, never skips, unless a real digest is set (or a writer waived it for a fork PR)."""
    problem = ready(dict(os.environ))
    assert problem is None, problem
    banned = vg.load_banned()
    assert offenders(ROOT, banned) == [], "remove the vendor name"


def test_the_placeholder_is_pinned_in_full() -> None:
    assert s.check_vendor_pin(ROOT) == []
    assert vg.PLACEHOLDER == s.PLACEHOLDER_DIGEST and len(s.PLACEHOLDER_DIGEST) == 64


@pytest.mark.planted(criterion=7)
@pytest.mark.parametrize(("env", "problem"), [
    ({"CI": "true"}, "the vendor-name gate is unset"),
    ({"CI": "true", "GTM_BANNED_DIGESTS": f"{s.PLACEHOLDER_DIGEST}:10"}, "the vendor-name gate is placeholder"),
    ({"CI": "true", "GTM_BANNED_DIGESTS": "not-a-digest"}, "unreadable"),
])  # fmt: skip
def test_planted_placeholder_or_missing_digest_fails_in_ci(env: dict[str, str], problem: str, tmp_path: Path) -> None:
    env = env | {"GTM_BANNED_DIGESTS_FILE": str(tmp_path / "none")}
    assert problem in (ready(env) or "")
    assert ready({**env, "CI": ""}) is None or "unreadable" in problem
    real = {"CI": "true", "GTM_BANNED_DIGESTS": f"{'a' * 64}:5", "GTM_BANNED_DIGESTS_FILE": str(tmp_path / "none")}
    assert ready(real) is None
    assert ready({**env, "GTM_VENDOR_GATE_WAIVED": "fork"}) is None or "unreadable" in problem


@pytest.mark.planted(criterion=7)
def test_planted_vendor_name_in_a_path_a_file_and_a_longer_word(copy: Path) -> None:
    write(copy, f"docs/{FAKE}-setup.md", "Setup.\n")
    write(copy, "docs/send.md", f"Send through https://api.{FAKE.upper()}.example/v3.\n")
    write(copy, "src/gtm_stack/keys.py", f"KEY = 'GTM_X{FAKE.upper()}X_KEY'\n")
    assert sorted(offenders(copy, FAKE_DIGESTS)) == ["content: docs/send.md", "content: src/gtm_stack/keys.py",
                                                     f"path: docs/{FAKE}-setup.md"]  # fmt: skip
    write(copy, "docs/blob.bin", "")
    (copy / "docs/blob.bin").write_bytes(b"\xff\xfe" + FAKE.encode())
    assert "content: docs/blob.bin" in offenders(copy, FAKE_DIGESTS)


@pytest.mark.planted(criterion=7)
def test_planted_changed_placeholder(copy: Path) -> None:
    edit(copy, "src/gtm_stack/core/vendor_gate.py", f'PLACEHOLDER = "{s.PLACEHOLDER_DIGEST}"', 'PLACEHOLDER = "0" * 64')
    assert s.check_vendor_pin(copy) == ["vendor_gate.PLACEHOLDER changed: the pinned placeholder digest is the only "
                                        "one that is not real"]  # fmt: skip
    edit(copy, "src/gtm_stack/core/vendor_gate.py", 'PLACEHOLDER = "0" * 64', 'STAND_IN = "0" * 64')
    assert s.check_vendor_pin(copy) == ["vendor_gate.py: PLACEHOLDER is missing"]


def test_the_waiver_is_only_for_forks() -> None:
    assert vg.waived({"GTM_VENDOR_GATE_WAIVED": "fork"}) and not vg.waived({"GTM_VENDOR_GATE_WAIVED": "yes"})
    assert not vg.waived({})
