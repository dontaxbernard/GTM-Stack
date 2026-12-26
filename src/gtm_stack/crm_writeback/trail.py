"""The audit trail of a CRM's cleanups: who asked for each change, which manager approved or skipped it and when, who
started it, and what came of it. It is read from the journal, which nothing here writes over (`review.py`,
`cleanup.py`), with the names from each run's own folder. Runs from before a manager had to approve say so."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from gtm_stack import crm_writeback as wb
from gtm_stack.crm_writeback import cleanup, review
from gtm_stack.quality import review_lists

FILE = "approvals.csv"
HEADER = ("asked_on", "asked_by", "manager", "manager_said", "answered_on", "change", "record", "name", "record_id",
          "merged_away_id", "field", "before", "after", "started_by", "started_on", "outcome", "outcome_on", "note",
          "run")  # fmt: skip
SAID = {"asked": "no answer yet", "approved": "approved", "returned": "sent back", "replaced": "asked again"}
NOBODY = "nobody was asked (before approvals)"


def rows(conn: sqlite3.Connection, tenant: str, crm: str, runs: Path) -> list[dict[str, str]]:
    """Newest run first: a line for each request that was not a yes, then one for each change."""
    out: list[tuple[object, ...]] = []
    for run in conn.execute(
            "SELECT r.run_id, r.approved_by, r.approved_at, c.status FROM crm_write_runs r JOIN crm_cleanups c ON "
            "c.tenant = r.tenant AND c.run_id = r.run_id WHERE r.tenant = ? AND r.crm = ? ORDER BY r.run_id DESC",
            (tenant, crm)).fetchall():  # fmt: skip
        out += _run(conn, tenant, run, runs / run["run_id"])
    for e in conn.execute("SELECT at, event, detail FROM integration_events WHERE tenant = ? AND provider = ? ORDER BY "
                          "event_id DESC", (tenant, review.LOG)):  # fmt: skip
        out.append(("", "", e["detail"], e["event"], e["at"], *[""] * 14))
    return [{k: "" if v is None else str(v) for k, v in zip(HEADER, line, strict=True)} for line in out]


def _run(conn: sqlite3.Connection, tenant: str, run: sqlite3.Row, folder: Path) -> list[tuple[object, ...]]:
    run_id, out, yes = run["run_id"], list[tuple[object, ...]](), None
    for r in conn.execute("SELECT * FROM reviews WHERE tenant = ? AND run_id = ? ORDER BY rowid", (tenant, run_id)):
        if r["status"] == "approved":
            yes = r
        else:
            out.append((r["asked_at"], r["asked_by"], r["manager"], SAID[r["status"]], r["answered_at"], "request",
                        *[""] * 11, r["note"], run_id))  # fmt: skip
    if yes is None and run["status"] == "planned":  # nothing came of it
        return out
    asked = (yes["asked_at"], yes["asked_by"], yes["manager"]) if yes else ("", "", "")
    answered, started = yes["answered_at"] if yes else "", (run["approved_by"], run["approved_at"])
    said = SAID["approved"] if yes else NOBODY
    before, names = _names(folder)
    for x in wb.rows(conn, tenant, run_id, *wb.STATUSES):
        skipped = cleanup.skipped(x)
        out.append((*asked, "skipped" if skipped else said, answered, "correct", cleanup.RECORD[x["object"]],
                    names.get((x["object"], x["record_id"]), ""), x["record_id"], "", x["field"], x["before"],
                    x["after"], *(("", "") if skipped else started), cleanup.outcome(x), x["at"], x["detail"],
                    run_id))  # fmt: skip
    for m in cleanup.merges(conn, tenant, run_id):
        skipped = cleanup.skipped(m)
        if m["status"] == "declined" or (m["status"] == "blocked" and not skipped):  # the manager never saw it
            continue
        out.append((*asked, "skipped" if skipped else said, answered, "merge", cleanup.RECORD[m["object"]],
                    cleanup._both(before.get(m["object"], {}), m), m["keep_id"], m["merge_id"], "", "", "",
                    *(("", "") if skipped else started), cleanup.OUTCOMES[m["status"]], m["at"], m["detail"],
                    run_id))  # fmt: skip
    return out


def _names(folder: Path) -> tuple[dict[str, Any], dict[tuple[str, str], str]]:
    """The names a run was planned with, or none when its folder is gone: the trail has the ids either way."""
    try:
        before, data = cleanup.load(folder)
    except wb.WritebackError:
        return {}, {}
    return before, cleanup.names_in(data)


def save(conn: sqlite3.Connection, tenant: str, crm: str, folder: Path) -> Path:
    """Write the trail beside the cleanup's lists, for a spreadsheet."""
    path = folder / FILE
    review_lists.save(path, HEADER, [tuple(r.values()) for r in rows(conn, tenant, crm, folder / "runs")])
    return path
