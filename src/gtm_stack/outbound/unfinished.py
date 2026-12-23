"""Who is part way through being contacted, so an import that leaves them out can keep them in or say who they are.

Addresses are never stored, so the next email to someone needs their row to stay in the imported files.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from gtm_stack.email_sending.suppression import stamp
from gtm_stack.outbound import Lead, sequences

ANSWERED = ("SELECT to_sha256 FROM outreach_log WHERE event IN ('replied', 'interested', 'not_interested', 'meeting', "
            "'stop') UNION SELECT to_sha256 FROM email_events WHERE kind = 'reply' UNION SELECT email_sha256 FROM "
            "email_suppressions WHERE scope = 'global'")  # fmt: skip


def people(conn: sqlite3.Connection, now: datetime) -> set[str]:
    """By their address's hash: everyone with a follow-up email still to come, a LinkedIn note or call but no email
    yet, or an accepted LinkedIn request and a message still to send. Not anyone who answered or may not be
    contacted, nor after `sequences.ENDS_AFTER`."""
    since = stamp(now - sequences.ENDS_AFTER)
    out, emailed = set[str](), set[str]()
    for r in conn.execute("SELECT tenant, to_sha256, started_at, lead FROM email_sequences WHERE crm = 'csv'"):
        emailed.add(r["to_sha256"])
        step, last = sequences.next_step(conn, r["tenant"], Lead(**json.loads(r["lead"])))
        if step and last["status"] == "sent" and r["started_at"] >= since:
            out.add(r["to_sha256"])
    events: dict[str, set[str]] = {}
    for r in conn.execute("SELECT to_sha256, event FROM outreach_log WHERE event IN ('sent', 'no_answer', 'accepted', "
                          "'messaged_again') AND at >= ?", (since,)):  # fmt: skip
        events.setdefault(r["to_sha256"], set()).add(r["event"])
    out |= {p for p, e in events.items() if p not in emailed or ("accepted" in e and "messaged_again" not in e)}
    return out - {r[0] for r in conn.execute(ANSWERED)}
