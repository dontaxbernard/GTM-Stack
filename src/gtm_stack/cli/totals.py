"""What GTM Stack has done for a business since it began, and month by month: the numbers on the results screen
(`cli/page_results.py`). It changes nothing.

    cleaned    `monthly.fixes`, so the screen and the owner's monthly page can't disagree
    found      deals and leads the missed-revenue list named, in the month it first did, at the amount the CRM held
               then. Two records of one deal that were merged since are one deal. What still had to be checked before
               calling was never counted. A deal that went quiet and was later lost is under both, so the two are
               never added together
    won        those same deals that the last CRM copy says are won, at the amount there now. Every one was open or
               lost when it was listed, so it was won after; that the list is why is not claimed

A duplicate has no dollar value of its own, so none is made up for it. Files have no lasting record ids to follow from
one import to the next, so for them only the newest list counts.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from gtm_stack import revenue
from gtm_stack.crm_writeback import cleanup
from gtm_stack.data import warehouse
from gtm_stack.outbound.monthly import Deal, Fixes, Month, fixes, local_day
from gtm_stack.revenue import listed

OBJECT = {revenue.QUIET: "opportunities", revenue.LOST: "opportunities", revenue.NEW_LEAD: "contacts"}


@dataclass(frozen=True)
class Newest:
    """The missed-revenue list as it is now."""

    made: datetime
    ready: dict[str, int]
    value: dict[str, dict[str, int]]  # by kind, then currency
    check_first: int
    no_calls_read: bool  # whether anyone who asked not to be called could be told apart


@dataclass
class Totals:
    crm: str
    fixes: Fixes
    found: dict[str, list[tuple[date, Deal]]] = field(default_factory=dict)  # by kind, with the day it was first listed
    looked: bool = False  # whether a list was ever made
    newest: Newest | None = None
    won: list[Deal] | None = None  # None: there is no copy of the CRM to see it in
    read: datetime | None = None  # when that copy was read

    @property
    def months(self) -> list[Month]:
        """Those in which something happened, newest first."""
        days = [f.day for f in self.fixes.all] + [day for some in self.found.values() for day, _ in some]
        return [Month(d) for d in sorted({d.replace(day=1) for d in days}, reverse=True)]


def newest(folder: Path) -> Newest | None:
    """The list last made there, or None when there is none that can be read."""
    try:
        s = json.loads((folder / listed.SUMMARY).read_text(encoding="utf-8"))
        ready = s["ready"]
        return Newest(datetime.fromisoformat(s["made_at"]), {k: int(ready[k]["records"]) for k in revenue.KINDS},
                      {k: {str(c): int(n) for c, n in ready[k]["value"].items()} for k in revenue.KINDS},
                      int(s["check_first"]), bool(s["do_not_call_read"]))  # fmt: skip
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _found(conn: sqlite3.Connection, tenant: str, crm: str, now_id: cleanup.NowIds) -> dict[
        str, list[tuple[date, Deal]]]:  # fmt: skip
    same: dict[tuple[str, str], list[sqlite3.Row]] = defaultdict(list)
    for r in conn.execute("SELECT * FROM revenue_listed WHERE tenant = ? AND crm = ? ORDER BY listed_at, record_id",
                          (tenant, crm)):  # fmt: skip
        same[r["kind"], now_id(OBJECT[r["kind"]], r["record_id"].removeprefix(f"{crm}:"))].append(r)
    out: dict[str, list[tuple[date, Deal]]] = {k: [] for k in revenue.KINDS}
    for (kind, record), rows in same.items():
        worth = next((r for r in rows if r["amount"]), rows[0])  # the first that said what it was worth
        out[kind].append((local_day(rows[0]["listed_at"]), Deal(record, "", worth["amount"], "", worth["currency"])))
    return out


def _won(db: Path, crm: str, ids: set[str], now_id: cleanup.NowIds) -> tuple[list[Deal], datetime | None]:
    won: dict[str, Deal] = {}
    with contextlib.closing(warehouse.connect(db)) as copy:
        warehouse.migrate(copy)
        read = copy.execute("SELECT at FROM crm_reads WHERE crm = ?", (crm,)).fetchone()
        for r in copy.execute("SELECT opp_id, amount, currency FROM opportunities WHERE outcome = 'won' AND "
                              "deleted_in_crm_at IS NULL ORDER BY opp_id"):  # fmt: skip
            # The copy may be from before a merge, and still hold both records of one deal.
            key = now_id("opportunities", r["opp_id"].removeprefix(f"{crm}:"))
            if key in ids and (key not in won or not won[key].amount):
                won[key] = Deal(key, "", r["amount"], "won", r["currency"])
    return list(won.values()), datetime.fromisoformat(read["at"]) if read else None


def build(conn: sqlite3.Connection, tenant: str, crm: str, folder: Path) -> Totals:
    """`folder` is where the CRM's copy and lists are."""
    out = Totals(crm, fixes(conn, tenant, crm), newest=newest(folder))
    out.looked = out.newest is not None
    if crm == "csv":
        return out
    now_id = cleanup.now_ids(conn, tenant, crm)
    out.found = _found(conn, tenant, crm, now_id)
    out.looked = out.looked or any(out.found.values())
    if (folder / "warehouse.db").is_file():
        ids = {d.key for kind in (revenue.QUIET, revenue.LOST) for _, d in out.found[kind]}
        out.won, out.read = _won(folder / "warehouse.db", crm, ids, now_id)
    return out
