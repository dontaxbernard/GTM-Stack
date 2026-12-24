"""One made-up business's month, put into the tables the results page reads."""

import json
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from gtm_stack import crm_writeback as wb
from gtm_stack import email_sending as mail
from gtm_stack.data import warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.email_sending import health
from gtm_stack.outbound import by_hand, monthly

MONTH = monthly.Month(date(2026, 12, 1))
NOW = datetime(2027, 1, 2, 18, tzinfo=UTC)
LISTED = """CREATE TABLE IF NOT EXISTS revenue_listed (tenant TEXT, crm TEXT, record_id TEXT, account_id TEXT,
    kind TEXT, listed_at TEXT, stage TEXT, outcome TEXT, amount INTEGER, currency TEXT, person_sha256 TEXT,
    PRIMARY KEY (tenant, crm, record_id, kind))"""  # planned by the missed-revenue list
MERGES = """CREATE TABLE IF NOT EXISTS crm_merges (tenant TEXT, run_id TEXT, crm TEXT, position INTEGER, keep_id TEXT,
    merge_id TEXT, result_id TEXT, status TEXT, detail TEXT, at TEXT, PRIMARY KEY (tenant, run_id, merge_id, keep_id))"""


def at(day: str, hour: int = 12) -> str:
    """A stamp like the warehouse's: "12-05" is December 5, 2026 and "2027-01-02" is written out."""
    return f"{day if len(day) == 10 else '2026-' + day}T{hour:02d}:00:00.000Z"


class World:
    def __init__(self, tenant: str = "acme", crm: str = "hubspot") -> None:
        self.tenant, self.crm = tenant, crm
        self.conn = warehouse.connect(":memory:")
        warehouse.migrate(self.conn)
        self.tables: dict[str, list[dict[str, Any]]] = {"accounts": [], "contacts": [], "opportunities": []}
        self.copy: Any = None  # set to a sentence for "no CRM copy"
        self.read = datetime(2027, 1, 2, tzinfo=UTC)
        self.n = 0

    def __del__(self) -> None:
        self.conn.close()

    # --- the CRM copy
    def company(self, key: str, *people: str, name: str | None = None, into: str | None = None) -> None:
        self.tables["accounts"].append({"account_id": key, "name": key.title() if name is None else name,
                                        "merged_into": into})  # fmt: skip
        self.tables["contacts"] += [{"account_id": key, "email_hash": email_hash(p)} for p in people]

    def deal(self, key: str, account: str, made: str, *, won: str = "", lost: str = "", amount: int | None = 1000,
             stage: str = "demo", currency: str | None = None) -> None:  # fmt: skip
        self.tables["opportunities"].append({
            "opp_id": key, "account_id": account, "stage": stage, "amount": amount, "currency": currency, "created_at": made,
            "closed_at": won or lost or None, "outcome": "won" if won else "lost" if lost else None})  # fmt: skip

    # --- what we did
    def emailed(self, who: str, when: str, *, status: str = "sent", tenant: str = "", provider: str = "gmail",
                message: str = "") -> None:  # fmt: skip
        self.n += 1
        self.conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                          "(?, ?, ?, ?, 'live', ?, ?)", (tenant or self.tenant, message or f"m{self.n}", provider,
                                                         when, email_hash(who), status))  # fmt: skip

    def log(self, who: str, event: str, when: str, *, channel: str = "email", tenant: str = "") -> None:
        self.conn.execute("INSERT INTO outreach_log (tenant, to_sha256, channel, event, day, at, logged_at) VALUES "
                          "(?, ?, ?, ?, ?, ?, ?)", (tenant or self.tenant, email_hash(who), channel, event,
                                                    when if event == "no_answer" else "", when, when))  # fmt: skip

    def says(self, who: str, event: str, when: str, *, channel: str = "email") -> str:
        """An answer, through the command a person records it with."""
        return by_hand.record(self.conn, self.tenant, channel, event, who, datetime.fromisoformat(when))

    def opted_out(self, who: str, when: str, *, kind: str = "unsubscribe") -> None:
        """What a mail provider reported by itself."""
        health.record(self.conn, self.tenant, "gmail", kind, address=who, at=datetime.fromisoformat(when))

    def checked(self, when: str = "2027-01-01T18:00:00.000Z", provider: str = "gmail") -> None:
        self.n += 1
        self.conn.execute("INSERT INTO integration_events (event_id, at, tenant, provider, event, detail) VALUES "
                          "(?, ?, ?, ?, ?, '')", (f"e{self.n}", when, self.tenant, provider, mail.REPLIES_CHECKED))

    def writeback(self) -> None:
        self.conn.execute("INSERT INTO integrations (tenant, provider, kind, secret_refs, settings) VALUES "
                          "(?, ?, 'crm_write', '{}', ?)",
                          (self.tenant, wb.provider_name(self.crm), '{"score_field": "gtm_score"}'))  # fmt: skip

    def run(self, run: str = "r1", *, undo_of: str | None = None, status: str = "applied", tenant: str = "",
            crm: str = "") -> None:  # fmt: skip
        self.conn.execute("INSERT INTO crm_write_runs (tenant, run_id, crm, account, kind, undo_of, made_at, "
                          "settings_sha256, status) VALUES (?, ?, ?, 'x', ?, ?, 'x', 'x', ?)",
                          (tenant or self.tenant, run, crm or self.crm, "undo" if undo_of else "write", undo_of, status))  # fmt: skip

    def wrote(self, record: str, when: str, *, run: str = "r1", field: str = "phone", before: str | None = None,
              status: str = "written", object: str = "accounts", tenant: str = "", crm: str = "") -> None:  # fmt: skip
        self.conn.execute("INSERT INTO crm_writes VALUES (?, ?, ?, ?, ?, ?, ?, 'new', ?, NULL, ?)",
                          (tenant or self.tenant, run, crm or self.crm, object, record, field, before, status, when))

    def merged(self, record: str, when: str, *, status: str = "merged", tenant: str = "") -> None:
        self.conn.execute(MERGES)
        self.conn.execute("INSERT INTO crm_merges (tenant, run_id, crm, position, keep_id, merge_id, status, at) VALUES "
                          "(?, 'r1', ?, 0, 'keep', ?, ?, ?)", (tenant or self.tenant, self.crm, record, status, when))

    def listed(self, deal: str, when: str, *, kind: str = "quiet", stage: str = "demo", outcome: str | None = None,
               tenant: str = "", crm: str = "") -> None:  # fmt: skip
        self.conn.execute(LISTED)
        self.conn.execute("INSERT INTO revenue_listed (tenant, crm, record_id, account_id, kind, listed_at, stage, "
                          "outcome) VALUES (?, ?, ?, 'x', ?, ?, ?, ?)", (tenant or self.tenant, crm or self.crm, deal, kind, when, stage,
                                                    outcome))  # fmt: skip

    # --- the page
    def report(self, *, now: datetime = NOW, month: monthly.Month = MONTH,
               decisions: Sequence[Mapping[str, Any]] | str = "no Engine") -> monthly.Report:  # fmt: skip
        return monthly.build(self.conn, self.tenant, self.crm, month, now, decisions=decisions,
                             copy=self.copy or (json.loads(json.dumps(self.tables)), self.read))  # fmt: skip


def credited() -> World:
    """Ana at Birch was emailed on December 1 and said yes on the 5th; a deal was opened on the 8th and won on the
    20th. Every plant in the tests changes one thing about it."""
    w = World()
    w.company("birch", "ana@birch.example")
    w.emailed("ana@birch.example", at("12-01"))
    w.says("ana@birch.example", "interested", at("12-05"))
    w.deal("d1", "birch", at("12-08"), won=at("12-20"))
    w.checked()
    return w


def days(n: float) -> timedelta:
    return timedelta(days=n)
