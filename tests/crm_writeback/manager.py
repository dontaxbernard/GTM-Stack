"""A manager who answers the page they are sent, as `assets/review.js` does it in their browser: read what it shows, say
yes or no to each merge, and sign with a passcode."""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import json
import random
from collections.abc import Collection
from typing import Any
from unittest.mock import patch

from gtm_stack.crm_writeback import cleanup, desk, review, review_page

PASSCODE = "seven red kites"  # made up


@functools.cache  # slow on purpose, and the same each time
def _key(passcode: str, salt: str, rounds: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", passcode.encode(), bytes.fromhex(salt), rounds)


def shown(page: str) -> dict[str, Any]:
    return dict(json.loads(review_page.shown_in(page)))


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def answer(page: str, *, skip: Collection[int] = (), back: str = "", passcode: str = PASSCODE, **wrong: str) -> str:
    """What the page gives the manager to send back. `wrong` replaces a part of it before it is signed."""
    text = review_page.shown_in(page)
    x, bits = json.loads(text), bytearray((len(json.loads(text)["items"]) + 7) // 8)
    for i in skip:
        bits[i // 8] |= 1 << (i % 8)
    key = _key(passcode, x["salt"], x["rounds"])
    body = {"r": x["request"], "a": "back" if back else "yes", "s": _b64(bytes(bits)), "t": "2026-12-25T18:00:00.000Z",
            "n": back, "d": hashlib.sha256(text.encode()).hexdigest()}  # fmt: skip
    if x["first"]:
        body["k"] = key.hex()
    words = _b64(json.dumps(body | wrong, separators=(",", ":"), ensure_ascii=False).encode())  # as JavaScript does
    return f"GTM-REVIEW.{words}.{_b64(hmac.new(key, words.encode(), hashlib.sha256).digest())}.END"


def quick() -> Any:
    """A passcode's key worked out in one round, for tests that are not about the passcode."""
    return patch.object(review, "ROUNDS", 1)


def approves(d: desk.Desk, run_id: str, *, skip: Collection[int] = ()) -> review.Review:
    """The whole round: a rep asks, the manager answers, and the answer is read."""
    with quick():
        _, page = d.ask(run_id, "Ray Pike")
    return d.hear(run_id, answer(page.read_text(encoding="ascii"), skip=skip))


def confirmed(d: desk.Desk, run_id: str, *, skip: Collection[int] = ()) -> desk.Confirmation:
    """The last question about a run, which is only asked once the manager said yes."""
    r = d.asked_about(run_id)
    if r is None or r.status != "approved":
        approves(d, run_id, skip=skip)
    return d.confirmation(run_id)


def sometimes(r: random.Random, d: desk.Desk, plan: cleanup.Plan) -> set[tuple[str, str]]:
    """For the stress runs: a manager who skips some merges, or answers it all with a yes later. Returns every merge that
    may not be sent now: a skipped one, and any that was only to go along with it."""
    if not plan.pairs or r.random() < 0.4:
        return set()
    no = {i for i in range(len(plan.pairs)) if r.random() < 0.3}
    approves(d, plan.run_id, skip=no)
    out = {(p.object, p.merge) for i, p in enumerate(plan.pairs) if i in no}
    while more := {(p.object, p.merge) for p in plan.pairs if p.via and (p.object, p.via) in out} - out:
        out |= more
    return out
