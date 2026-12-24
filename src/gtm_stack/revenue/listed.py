"""What the business's own database knows about the list: who GTM Stack already contacted, and the first time each
record was listed (`revenue_listed`), so a deal that comes back later can be told from one that was never quiet."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Sequence
from datetime import datetime

from gtm_stack import email_sending as mail
from gtm_stack.email_sending.suppression import stamp
from gtm_stack.revenue import Listed

CALL_LIST, SUMMARY = "missed_revenue.csv", "missed_revenue.json"
FILES = (CALL_LIST, SUMMARY)
HALVES = tuple(f"{f}.partial" for f in FILES)  # what a run that was cut off leaves


def contacted(conn: sqlite3.Connection, tenant: str) -> dict[str, str]:
    """When each person was last emailed, written to on LinkedIn or called through GTM Stack, by address hash. A draft
    counts, since a person may have sent it."""
    marks = ", ".join("?" for _ in mail.SPENT)
    return {r[0]: r[1] for r in conn.execute(
        "SELECT person, max(at) FROM (SELECT to_sha256 AS person, at FROM email_sends WHERE tenant = ? AND "  # nosec B608
        f"status IN ({marks}) AND message_id NOT LIKE 'email-test.%' UNION ALL "
        "SELECT to_sha256, at FROM outreach_log WHERE tenant = ? AND event NOT IN ('shown', 'stop')) GROUP BY person",
        (tenant, *mail.SPENT, tenant))}  # fmt: skip


def stopped(conn: sqlite3.Connection) -> set[str]:
    """The hashes of everyone who asked not to be contacted: of their phone numbers, and of their address as the CRM
    copy hashes it, which keeps a +tag the do-not-email list drops."""
    asked = mail.stopped_digests(conn)
    return asked | {r[0] for r in conn.execute("SELECT to_sha256, list_sha256 FROM person_ids") if r[1] in asked}


def remember(conn: sqlite3.Connection, tenant: str, crm: str, rows: Collection[Listed], at: datetime) -> int:
    """Note each ready record's first listing for each reason, and return how many are new. The first is never
    overwritten: it is how the record stood before anyone worked it."""
    with conn:
        return sum(conn.execute(
            "INSERT INTO revenue_listed (tenant, crm, record_id, account_id, kind, listed_at, stage, outcome, amount, "
            "currency, person_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (tenant, crm, r.record_id, r.account_id, r.kind, stamp(at), r.stage, r.outcome, r.amount, r.currency,
             r.person_sha256)).rowcount for r in rows if not r.check)  # fmt: skip


def links(crm: str, rows: Sequence[Listed], base: str) -> list[str]:
    """The address that opens each record in the CRM, or "" when `base` (HubSpot's portal number, Salesforce's own
    address) wasn't given or the records came from a file."""
    kinds = {"new_lead": "0-1"}  # HubSpot's object type for a contact; a deal is 0-3
    out = []
    for r in rows:
        rid = r.record_id.removeprefix(f"{crm}:")
        out.append("" if not base or crm == "csv" else f"{base}/{rid}" if crm == "salesforce" else
                   f"https://app.hubspot.com/contacts/{base}/record/{kinds.get(r.kind, '0-3')}/{rid}")  # fmt: skip
    return out
