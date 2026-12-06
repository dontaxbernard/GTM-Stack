"""The vendor-name gate: a placeholder digest means "not yet configured", and a live run refuses to start on it."""

import hashlib
from pathlib import Path

import pytest

from gtm_stack.cli import demo
from gtm_stack.core import vendor_gate as vg

REAL = hashlib.sha256(b"zzzzzzzzz").hexdigest()
PLACEHOLDER = f"{vg.PLACEHOLDER}:10"
NO_FILE = {"GTM_BANNED_DIGESTS_FILE": "/nonexistent/banned"}


def test_digest_configuration(tmp_path: Path) -> None:
    assert vg.load_banned({"GTM_BANNED_DIGESTS": f"{REAL}:9"}) == {REAL: 9}
    listed = tmp_path / "banned"
    listed.write_text(f"{REAL}:9\n")
    assert vg.load_banned({"GTM_BANNED_DIGESTS_FILE": str(listed)}) == {REAL: 9}
    assert vg.load_banned({"GTM_BANNED_DIGESTS_FILE": str(tmp_path / "missing")}) == {}
    with pytest.raises(ValueError):
        vg.load_banned({"GTM_BANNED_DIGESTS": "not-a-digest"})


def test_the_placeholder_is_not_yet_configured() -> None:
    assert vg.status({}) == "unset"
    assert vg.status({vg.PLACEHOLDER: 10}) == "placeholder"
    assert vg.status({vg.PLACEHOLDER: 10, REAL: 9}) == "configured"
    assert vg.status({REAL: 9}) == "configured"


def test_mock_mode_never_needs_a_real_digest() -> None:
    assert vg.require_ready({}) == "mock"
    assert vg.require_ready({"GTM_SENDING_MODE": "mock", "GTM_BANNED_DIGESTS": "garbage"}) == "mock"


@pytest.mark.parametrize(
    ("digests", "error"),
    [("", "gate is unset"), (PLACEHOLDER, "gate is placeholder (not yet configured)"), ("garbage", "unreadable")],
)
def test_live_mode_fails_loudly_without_a_real_digest(digests: str, error: str) -> None:
    with pytest.raises(vg.VendorNotConfigured, match=error.replace("(", r"\(").replace(")", r"\)")):
        vg.require_ready({"GTM_SENDING_MODE": "live", "GTM_BANNED_DIGESTS": digests, **NO_FILE})


def test_live_mode_starts_with_a_real_digest() -> None:
    assert vg.require_ready({"GTM_SENDING_MODE": "live", "GTM_BANNED_DIGESTS": f"{PLACEHOLDER},{REAL}:9"}) == "live"


@pytest.mark.parametrize("mode", ["Live", "real", ""])
def test_an_unknown_mode_is_refused(mode: str) -> None:
    with pytest.raises(vg.VendorNotConfigured, match="must be mock or live"):
        vg.require_ready({"GTM_SENDING_MODE": mode})


def test_the_demo_refuses_to_start_live_on_the_placeholder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GTM_SENDING_MODE", "live")
    monkeypatch.setenv("GTM_BANNED_DIGESTS", PLACEHOLDER)
    said: list[str] = []
    assert demo.main(["--out", str(tmp_path / "out"), "--only", "guard"], said.append) == 1
    assert said == [said[0]] and said[0].startswith("demo: REFUSED: live sending refused")
    assert not (tmp_path / "out").exists()  # refused before anything ran


def test_the_docs_name_the_sending_kill_switch_that_email_sending_reads() -> None:
    docs = Path(__file__).resolve().parents[2] / "docs"
    assert "Set `GTM_SENDING_MODE=mock`" in (docs / "incidents.md").read_text(encoding="utf-8")
    assert "- `GTM_SENDING_MODE=live`. Unset or `mock`" in (docs / "email.md").read_text(encoding="utf-8")
