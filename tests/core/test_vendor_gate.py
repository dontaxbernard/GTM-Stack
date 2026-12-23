"""The vendor-name gate: a placeholder digest means "not yet configured"."""

import hashlib
from pathlib import Path

import pytest

from gtm_stack.core import vendor_gate as vg

REAL = hashlib.sha256(b"zzzzzzzzz").hexdigest()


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


def test_the_docs_name_the_sending_kill_switch_that_email_sending_reads() -> None:
    docs = Path(__file__).resolve().parents[2] / "docs"
    assert "Set `GTM_SENDING_MODE=mock`" in (docs / "incidents.md").read_text(encoding="utf-8")
    assert "- `GTM_SENDING_MODE=live`. Unset or `mock`" in (docs / "email.md").read_text(encoding="utf-8")
