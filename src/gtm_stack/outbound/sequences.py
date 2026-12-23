"""Follow-ups: which leads whose first email was sent are due their next one.

A step is due its planned number of days after the step before it was sent (day 3, then 4 days later), so a late
follow-up pushes the next one back and two never go out together. A sequence ends when an email of it may or may not
have gone out, or 30 days after its first email; `outbound-send` ends it when the contact answers.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from gtm_stack import email_sending as mail
from gtm_stack.email_sending.suppression import stamp
from gtm_stack.outbound import Lead

ENDS_AFTER = timedelta(days=30)
VERSION_CHANGED = "its test or version changed after the first contact"


class InTest(Protocol):
    """Whatever has a test and a version: a lead, or a row of the by-hand log."""

    @property
    def test(self) -> str | None: ...
    @property
    def version(self) -> str | None: ...


@dataclass(frozen=True)
class Arm:
    test: str | None
    version: str | None


@dataclass(frozen=True)
class Due:
    lead: Lead
    step: int  # which of the lead's steps
    to_sha256: str  # the address the first email went to
    started_at: str
    provider: str  # that sent the step before


def message_id(lead: Lead, step: int) -> str:
    return f"{lead.account_id}.{lead.contact_id}.{lead.steps[step]['day']}"


def start(conn: sqlite3.Connection, tenant: str, crm: str, lead: Lead, address: str, at: datetime) -> None:
    """Remember a lead whose first email was sent."""
    with conn:
        conn.execute("INSERT INTO email_sequences (tenant, crm, account_id, contact_id, to_sha256, started_at, lead) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (tenant, crm, lead.account_id, lead.contact_id,
                                                      mail.email_hash(address), stamp(at), json.dumps(asdict(lead))))


def version_fits(conn: sqlite3.Connection, tenant: str, to_sha256: str, lead: InTest) -> bool:
    """False when the lead's test or version is not the one this person was first contacted with."""
    kept = conn.execute("SELECT test, version FROM email_test_versions WHERE tenant = ? AND to_sha256 = ?",
                        (tenant, to_sha256)).fetchone()  # fmt: skip
    return lead.test is None or kept is None or tuple(kept) == (lead.test, lead.version)


def keep_version(conn: sqlite3.Connection, tenant: str, to_sha256: str, lead: InTest, at: datetime) -> bool:
    """Keep the version of a lead being contacted for the first time. Nothing ever changes it: False when another is
    already kept. A lead in no test has none to keep."""
    if lead.test is not None:
        with conn:
            conn.execute("INSERT INTO email_test_versions (tenant, to_sha256, test, version, at) "
                         "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                         (tenant, to_sha256, lead.test, lead.version, stamp(at)))  # fmt: skip
    return version_fits(conn, tenant, to_sha256, lead)


def next_step(conn: sqlite3.Connection, tenant: str, lead: Lead) -> tuple[int, Any]:
    """Which of the lead's emails comes next, and the send before it; 0 when it is finished (or its first email was
    erased)."""
    gone = [conn.execute("SELECT status, at, provider FROM email_sends WHERE tenant = ? AND message_id = ? AND "
                         "status IN (?, ?, ?, ?)", (tenant, message_id(lead, k), *mail.SPENT)).fetchone()
            for k in range(len(lead.steps))]  # fmt: skip
    step = gone.index(None) if None in gone else 0
    return step, gone[step - 1]


def due(conn: sqlite3.Connection, tenant: str, crm: str, now: datetime,
        skip: Callable[[Lead, str], None]) -> list[Due]:  # fmt: skip
    """Each running sequence's next step, when its day has come. One not due yet, or finished, is passed over."""
    out = []
    for row in conn.execute("SELECT * FROM email_sequences WHERE tenant = ? AND crm = ? AND started_at >= ? "
                            "ORDER BY started_at, account_id", (tenant, crm, stamp(now - ENDS_AFTER))).fetchall():
        lead = Lead(**json.loads(row["lead"]))
        step, last = next_step(conn, tenant, lead)
        if step == 0:
            continue
        wait = timedelta(days=lead.steps[step]["day"] - lead.steps[step - 1]["day"])
        if last["at"] > stamp(now - wait):
            continue
        if last["status"] != "sent":
            skip(lead, "its last email isn't known to be sent (a draft, or a lost answer)")
        else:
            out.append(Due(lead, step, row["to_sha256"], row["started_at"], last["provider"]))
    return out
