from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from gtm_stack.core import webhooks as w

KEY = b"0123456789abcdef-test-key"
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
STAMP = str(int(NOW.timestamp()))


def headers(body: bytes, stamp: str = STAMP, key: bytes = KEY) -> dict[str, str]:
    return {"X-Timestamp": stamp, "X-Signature": w.sign(key, stamp, body)}


def test_a_genuine_fresh_delivery_verifies_with_any_header_case() -> None:
    assert w.verify(KEY, headers(b"{}"), b"{}", now=NOW) is None
    lower = {k.lower(): v for k, v in headers(b"{}").items()}
    assert w.verify(KEY, lower, b"{}", now=NOW + timedelta(minutes=4)) is None


@pytest.mark.parametrize(
    ("hdrs", "reason"),
    [
        ({}, "missing signature"),
        ({"X-Timestamp": STAMP}, "missing signature"),
        ({"X-Timestamp": "１２３", "X-Signature": "sha256=x"}, "bad timestamp"),  # non-ASCII digits
        ({"X-Timestamp": "-5", "X-Signature": "sha256=x"}, "bad timestamp"),
        ({"X-Timestamp": "9" * 30, "X-Signature": "sha256=x"}, "bad timestamp"),  # out of range
        (headers(b"{}", stamp=str(int(NOW.timestamp()) - 301)), "stale timestamp"),
        (headers(b"{}", stamp=str(int(NOW.timestamp()) + 301)), "stale timestamp"),
        (headers(b"{}", key=b"another-key-of-16-bytes"), "bad signature"),
        ({"X-Timestamp": STAMP, "X-Signature": "sha256=\u00e9"}, "bad signature"),  # non-ASCII: refused, no crash
    ],
)
def test_every_refusal_reason(hdrs: dict[str, str], reason: str) -> None:
    assert w.verify(KEY, hdrs, b"{}", now=NOW) == reason


def test_a_short_or_empty_secret_never_verifies_anything() -> None:
    for secret in (b"", b"short"):
        with pytest.raises(ValueError):
            w.verify(secret, headers(b"{}", key=secret), b"{}", now=NOW)


@given(st.binary(max_size=64), st.binary(min_size=1, max_size=8))
def test_any_change_to_the_body_fails(body: bytes, extra: bytes) -> None:
    assert w.verify(KEY, headers(body), body + extra, now=NOW) == "bad signature"
