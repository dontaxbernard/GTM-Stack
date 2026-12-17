"""Signed webhook deliveries: HMAC-SHA256 over "<timestamp>.<body>", checked in constant time.

A delivery carries `X-Signature: sha256=<hex>` and `X-Timestamp: <Unix seconds>`. A timestamp outside the
tolerance window is refused, so an old delivery cannot be replayed.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

MIN_SECRET = 16
TOLERANCE = timedelta(minutes=5)


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def verify(
    secret: bytes, headers: Mapping[str, str], body: bytes, *, now: datetime, tolerance: timedelta = TOLERANCE
) -> str | None:
    """None when the delivery is genuine and fresh, else the reason it is refused."""
    if len(secret) < MIN_SECRET:
        raise ValueError("webhook secret too short")  # an empty secret must never verify anything
    h = {k.lower(): v for k, v in headers.items()}
    signature, stamp = h.get("x-signature"), h.get("x-timestamp")
    if not signature or not stamp:
        return "missing signature"
    if not (stamp.isascii() and stamp.isdigit()):
        return "bad timestamp"
    try:
        sent = datetime.fromtimestamp(int(stamp), UTC)
    except (OverflowError, OSError, ValueError):
        return "bad timestamp"
    if abs(now - sent) > tolerance:
        return "stale timestamp"
    # Compared as bytes: a forged header with non-ASCII text is refused, not a crash (str compare raises on it).
    if not hmac.compare_digest(sign(secret, stamp, body).encode(), signature.encode()):
        return "bad signature"
    return None
