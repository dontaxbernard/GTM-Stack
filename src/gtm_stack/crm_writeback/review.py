"""A manager's yes before anything permanent is sent. Design: docs/designs/21-manager-approval.md.

    ask       write the page the manager opens (`review_page.py`), about exactly what a run would do
    hear      take the manager's signed answer: which changes they approved, and which they skipped
    require   refuse unless a manager approved this run as it is now. Called just before the first write

`trail.py` lists who asked, who approved or skipped each merge, when, and what came of it.

The page is one file. The person who asks sends it from their own mailbox, and pastes the answer that comes back, so no
records pass through a server of ours. The answer is signed with a key worked out from the manager's passcode. Their
first answer sets the passcode. The key is on this computer to check the next answer with, so whoever can read its
database could sign too: this shows who approved, and stops a mistake or a shortcut, not a thief at the keyboard.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm_writeback as wb
from gtm_stack.core import days
from gtm_stack.crm_writeback import review_page

ROUNDS = 600_000  # of PBKDF2, in the manager's browser, for a passcode a person can remember
LOG = "review"  # its rows in `integration_events`
LONGEST_NAME, LONGEST_NOTE = 100, 500
CODE = re.compile(r"GTM-REVIEW\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]{43})\.END")
BROKEN = "that answer is cut off or changed: copy all of it again, from GTM-REVIEW to END"


@dataclass(frozen=True)
class Item:
    """One change the manager says yes or no to. `ids` name it in the journal; the rest is what they read. For a
    corrected value, `field` is its name, and `goes` and `stays` are what it says now and after."""

    ids: tuple[str, ...]
    what: str  # "company"
    goes: str
    stays: str
    doubt: str = ""
    lost: Sequence[tuple[str, str, str]] = ()  # field, the value that goes, the one that stays
    field: str = ""
    name: str = ""  # whose value it is
    why: str = ""  # where the new value comes from


@dataclass(frozen=True)
class Words:
    """What the page calls the changes it asks about."""

    one: str = "merge"  # "Approve 12 merges"
    goes: str = "goes into the other"  # "This company goes into the other"
    stays: str = "This one stays"
    warning: str = ("A merge is permanent. Two records become one, and your CRM can't split them again. Every record "
                    "is saved first.")  # fmt: skip


MERGE = Words()


@dataclass(frozen=True)
class Review:
    """One request, and its answer once there is one."""

    request_id: str
    crm: str
    run_id: str
    seal: str
    lists: str
    shown_sha256: str
    items: Sequence[Sequence[str]]
    manager: str
    asked_by: str
    asked_at: str
    status: str
    skipped: Sequence[int]
    note: str
    signed_at: str
    answered_at: str

    @property
    def approved(self) -> int:
        return len(self.items) - len(self.skipped) if self.status == "approved" else 0

    def said(self, *, yes: bool) -> str:
        """How many of each kind were approved, or skipped: "12 merges and 3 corrections", "" for none."""
        no = set(self.skipped)
        mine = [x for i, x in enumerate(self.items) if self.status == "approved" and (i in no) != yes]
        return counted(sum(len(x) == 2 for x in mine), sum(len(x) == 3 for x in mine))

    @property
    def asks(self) -> str:
        return counted(sum(len(x) == 2 for x in self.items), sum(len(x) == 3 for x in self.items))


def counted(merges: int, corrections: int) -> str:
    return " and ".join(f"{n} {what}{'s' * (n != 1)}" for n, what in ((merges, "merge"), (corrections, "correction"))
                        if n)  # fmt: skip


def full_name(typed: str) -> str:
    name = " ".join(typed.split())
    if len(name.split()) < 2 or len(name) > LONGEST_NAME or not name.isprintable():
        raise wb.WritebackError("type your full name; nothing changed")
    return name


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def _review(r: sqlite3.Row) -> Review:
    return Review(r["request_id"], r["crm"], r["run_id"], r["seal"], r["lists"], r["shown_sha256"],
                  json.loads(r["items"]), r["manager"], r["asked_by"], r["asked_at"], r["status"],
                  json.loads(r["skipped"] or "[]"), r["note"] or "", r["signed_at"] or "",
                  r["answered_at"] or "")  # fmt: skip


def last(conn: sqlite3.Connection, tenant: str, kind: str, *, run_id: str = "", crm: str = "") -> Review | None:
    """The newest request about a run, or about any run of a CRM."""
    column, value = ("run_id", run_id) if run_id else ("crm", crm)
    r = conn.execute(f"SELECT * FROM reviews WHERE tenant = ? AND kind = ? AND {column} = ? "  # nosec B608
                     "ORDER BY rowid DESC LIMIT 1", (tenant, kind, value)).fetchone()  # fmt: skip
    return _review(r) if r else None


def _manager(conn: sqlite3.Connection, tenant: str, name: str) -> dict[str, Any]:
    """The manager's row, made the first time they are asked."""
    for r in conn.execute("SELECT * FROM review_managers WHERE tenant = ?", (tenant,)):
        if _same(r["name"], name):
            return dict(r)
    conn.execute("INSERT INTO review_managers (tenant, name, salt) VALUES (?, ?, ?)",
                 (tenant, name, secrets.token_hex(16)))  # fmt: skip
    return _manager(conn, tenant, name)


def ask(conn: sqlite3.Connection, tenant: str, kind: str, crm: str, run_id: str, *, seal: str, lists: str,
        manager: str, asked_by: str, items: Sequence[Item], where: str, path: Path,
        words: Words = MERGE, now: datetime | None = None) -> Review:  # fmt: skip
    """Write the manager's page to `path`. Asking again about the same thing makes a new page, and only the
    answer to the newest counts."""
    asked_by = full_name(asked_by)
    old = last(conn, tenant, kind, run_id=run_id)
    if old and old.status == "approved" and old.seal == seal:
        raise wb.WritebackError(f"{old.manager} already approved this, on {days.stamped(old.answered_at)}")
    request_id, at = secrets.token_hex(8), wb.stamp(now or datetime.now(UTC))
    with conn:
        m = _manager(conn, tenant, manager)
        shown = review_page.data({
            "request": request_id, "business": tenant, "where": where, "manager": manager, "asked_by": asked_by,
            "asked_at": at, "run": run_id, "salt": m["salt"], "rounds": ROUNDS, "first": m["key"] is None,
            "words": asdict(words), "set_at": m["set_at"] or "", "cleared_at": m["cleared_at"] or "",
            "items": [{k: v for k, v in asdict(i).items() if k != "ids"} for i in items]})  # fmt: skip
        conn.execute("UPDATE reviews SET status = 'replaced' WHERE tenant = ? AND run_id = ? AND status = 'asked'",
                     (tenant, run_id))  # fmt: skip
        conn.execute("INSERT INTO reviews (tenant, request_id, kind, crm, run_id, seal, lists, shown_sha256, items, "
                     "manager, asked_by, asked_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'asked')",
                     (tenant, request_id, kind, crm, run_id, seal, lists, hashlib.sha256(shown.encode()).hexdigest(),
                      json.dumps([i.ids for i in items]), manager, asked_by, at))  # fmt: skip
        new = path.with_suffix(".new")
        new.write_text(review_page.document(shown), encoding="ascii")
        new.replace(path)  # last: a page that can't be written leaves no request
    made = last(conn, tenant, kind, run_id=run_id)
    assert made is not None  # nosec B101 - written just above
    return made


# --- the answer -----------------------------------------------------------------------------------------------------


def _bytes(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _read(pasted: str) -> list[tuple[str, str, dict[str, Any]]]:
    """Each whole answer in what was pasted: its text, its signature and what it says. An email may break the lines,
    and put `>` before each."""
    out = []
    for text, sign in CODE.findall(re.sub(r"[\s>\u200b\u00ad]", "", pasted)):
        try:
            said = json.loads(_bytes(text))
            if not isinstance(said, dict) or not all(isinstance(v, str) for v in said.values()):
                raise ValueError
        except ValueError:  # bad base64, not UTF-8 or not JSON
            raise wb.WritebackError(BROKEN) from None
        out.append((text, sign, said))
    if not out:
        raise wb.WritebackError(BROKEN if "GTM-REVIEW" in pasted else
                                "there is no answer in that: paste the whole reply your manager sent")  # fmt: skip
    return out


def _skipped(text: str, n: int) -> list[int]:
    """The changes said no to, from one bit for each."""
    try:
        raw = _bytes(text)
    except ValueError:
        raise wb.WritebackError(BROKEN) from None
    out = [i for i in range(len(raw) * 8) if raw[i // 8] >> (i % 8) & 1]
    if len(raw) != (n + 7) // 8 or (out and out[-1] >= n):
        raise wb.WritebackError(BROKEN)
    return out


def hear(conn: sqlite3.Connection, tenant: str, kind: str, run_id: str, pasted: str, *, seal: str,
         now: datetime | None = None) -> Review:  # fmt: skip
    """Check and keep the manager's answer about a run. The caller's transaction holds it, so that what it does with the
    skipped changes is kept with it, or neither is."""
    r = last(conn, tenant, kind, run_id=run_id)
    if r is None:
        raise wb.WritebackError("nobody was asked about this yet: send it to your manager first")
    found = [x for x in _read(pasted) if x[2].get("r") == r.request_id]
    if not found:
        raise wb.WritebackError("that is the answer to another request: paste the one to the page you sent last")
    if r.status != "asked":
        raise wb.WritebackError(f"{r.manager} already answered this, on {days.stamped(r.answered_at)}")
    if r.seal != seal:
        raise wb.WritebackError("the cleanup changed after your manager was asked: send it again")
    text, sign, said = found[-1]
    m = _manager(conn, tenant, r.manager)
    try:
        key = bytes.fromhex(m["key"] or said.get("k", ""))
    except ValueError:
        raise wb.WritebackError(BROKEN) from None
    if len(key) != 32:
        raise wb.WritebackError(f"{r.manager} had a passcode when this page was made, and it was cleared since: send "
                                "it again")  # fmt: skip
    if not hmac.compare_digest(hmac.new(key, text.encode(), hashlib.sha256).digest(), _bytes(sign)):
        raise wb.WritebackError(f"that is not the passcode {r.manager} set, or the answer was changed: nothing is "
                                "approved. Ask them to answer again")  # fmt: skip
    if said.get("d") != r.shown_sha256 or said.get("a") not in ("yes", "back"):
        raise wb.WritebackError("the page your manager answered is not the one that was sent: nothing is approved")
    skipped = _skipped(said.get("s", ""), len(r.items))
    at = wb.stamp(now or datetime.now(UTC))
    if m["key"] is None:
        conn.execute("UPDATE review_managers SET key = ?, set_at = ? WHERE tenant = ? AND name = ?",
                     (key.hex(), at, tenant, m["name"]))  # fmt: skip
        ig.log_event(conn, tenant, LOG, "passcode set", m["name"])
    conn.execute("UPDATE reviews SET status = ?, skipped = ?, note = ?, answer = ?, signed_at = ?, answered_at = ? "
                 "WHERE tenant = ? AND request_id = ?",
                 ("approved" if said["a"] == "yes" else "returned", json.dumps(skipped),
                  said.get("n", "")[:LONGEST_NOTE], f"{text}.{sign}", said.get("t", "")[:40], at, tenant,
                  r.request_id))  # fmt: skip
    heard = last(conn, tenant, kind, run_id=run_id)
    assert heard is not None  # nosec B101 - read above
    return heard


def require(conn: sqlite3.Connection, tenant: str, kind: str, run_id: str, *, seal: str) -> Review:
    """The manager's yes to a run as it is now, or a refusal that says what is missing."""
    r = last(conn, tenant, kind, run_id=run_id)
    if r is None or r.status == "replaced":
        raise wb.WritebackError("your manager has not been asked about this yet, so nothing is sent: send it to them "
                                "first")  # fmt: skip
    if r.status == "asked":
        raise wb.WritebackError(f"{r.manager} has not answered yet, so nothing is sent")
    if r.status == "returned":
        raise wb.WritebackError(f"{r.manager} sent this back, so nothing is sent: change the answers and get it ready "
                                "again")  # fmt: skip
    if r.seal != seal:
        raise wb.WritebackError(f"this is not what {r.manager} approved, so nothing is sent: send it to them again")
    return r


def clear(conn: sqlite3.Connection, tenant: str, name: str) -> None:
    """Forget a manager's passcode, so that their next answer sets a new one. The next page tells them it was done."""
    with conn:
        m = _manager(conn, tenant, name)
        conn.execute("UPDATE review_managers SET key = NULL, set_at = NULL, cleared_at = ? WHERE tenant = ? AND "
                     "name = ?", (wb.stamp(datetime.now(UTC)), tenant, m["name"]))  # fmt: skip
        ig.log_event(conn, tenant, LOG, "passcode cleared", m["name"])


def lists_mark(files: Iterable[Path]) -> str:
    """Says whether the answered lists are still the ones a request was made from."""
    return hashlib.sha256(b"\0".join(p.read_bytes() for p in files)).hexdigest()
