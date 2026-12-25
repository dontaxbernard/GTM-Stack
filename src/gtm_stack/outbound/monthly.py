"""One month of results for a business's owner: what was fixed in the CRM, what our outreach brought in, which messages
won their test and the meetings booked. Counts only what the records tie to our work, and changes nothing.

A number nobody measured is None ("Not measured"), never 0. One that may still be too low is "At least".

    records fixed     records write-back changed and that were not put back, and duplicates it merged; lead scores and
                      owners are left out, since those are routine and fix nothing
    meetings          people we had already contacted, who booked one this month
    new deals         a deal opened this month, 1 to 90 days after someone at that company, already contacted by us,
                      said yes (interested, or a meeting). Not on the same day, since nothing says which came first, and
                      not when the company was a customer or had a deal open, then or just before this one
    won               those same deals, once the CRM says they are won, in the month they closed
    deals revived     deals on the missed-revenue list as quiet or lost, where someone at that company, contacted by us,
                      said yes this month, 1 to 90 days after the deal was listed, and the deal has moved since it was
                      listed. The CRM copy has no date for a move, so it may have come first
    tests             the GTM Engine's own verdicts. A lead it isn't at least fairly sure of is no winner, nor is a
                      version that broke a safety limit

Money is the CRM's own deal amount. Days are those of the computer GTM Stack runs on.
"""

from __future__ import annotations

import functools
import html
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from gtm_stack import crm_writeback as wb
from gtm_stack import email_sending as mail
from gtm_stack.crm_writeback import hubspot, salesforce
from gtm_stack.data import engine_link
from gtm_stack.email_sending.suppression import stamp
from gtm_stack.outbound import by_hand, metrics

TIE = timedelta(days=90)  # a deal opened longer than this after the interest isn't put down to it
SHOWN = 5  # deals listed by name, so the page stays one page
TESTS = 3  # and tests, which take three lines each
MEANS = {"interested": ("yes",), "meeting": ("yes", "meeting"), "not_interested": ("no",), "stop": ("no",)}
OWNERS = {"hubspot": hubspot.ADAPTER.owner_fields, "salesforce": salesforce.ADAPTER.owner_fields, "csv": ()}
HIDDEN = "see the record"  # what the missed-revenue list writes for a stage that may hold a phone number or address
PROVEN = ("medium", "high")  # the Engine's confidence at which it lets a result become a lesson
Rows = Sequence[Mapping[str, Any]]


@dataclass(frozen=True)
class Month:
    first: date

    @property
    def after(self) -> date:
        return (self.first + timedelta(days=32)).replace(day=1)

    @property
    def end(self) -> datetime:
        """The first moment after it, where GTM Stack runs."""
        return datetime(self.after.year, self.after.month, 1).astimezone()

    def over(self, now: datetime) -> bool:
        return now >= self.end

    def has(self, day: date | None) -> bool:
        return day is not None and self.first <= day < self.after


@dataclass(frozen=True)
class Figure:
    """A number, or None when nobody measured it. `why` says what is missing whenever it isn't exact."""

    value: int | None
    why: str = ""

    def __str__(self) -> str:
        if self.value is None:
            return "Not measured"
        return f"At least {self.value:,}" if self.why else f"{self.value:,}"


def partial(value: int, why: str) -> Figure:
    """What was counted, when something may be missing: a 0 then says nothing."""
    return Figure(value or None, why) if why else Figure(value)


@dataclass(frozen=True)
class Deal:
    key: str  # its id in the CRM
    company: str
    amount: int | None
    state: str  # open, won or lost
    currency: str | None = None  # None is read as dollars


@dataclass(frozen=True)
class Test:
    channel: str
    verdict: str
    detail: str
    winner: bool


@dataclass
class Report:
    month: Month
    now: datetime
    fixed: Figure
    changes: str  # what was done to those records
    meetings: Figure
    revived: Figure
    revived_deals: list[Deal]
    new_deals: Figure
    deals: list[Deal]
    won: Figure
    won_deals: list[Deal]
    winners: Figure
    tests: list[Test]
    running: int
    left_out: list[str] = field(default_factory=list)  # what we saw and did not count, with why
    crm_read: datetime | None = None


def local_day(at: str) -> date:
    return date.fromisoformat(by_hand.local_day(datetime.fromisoformat(at)))


def crm_day(at: str | None) -> date | None:
    """The day a CRM gives. Exactly midnight UTC is a date with no time, so it is not moved to the day before. A year
    like 0001 or 9999 is a placeholder somebody's tool filled in, so it is no date."""
    try:
        when = datetime.fromisoformat(at or "")
    except ValueError:
        return None
    if not 1970 <= when.year <= 2100:
        return None
    return when.date() if when.strftime("%H%M%S") == "000000" else date.fromisoformat(by_hand.local_day(when))


def _count(n: int, what: str, many: str = "") -> str:
    return f"{n:,} {what if n == 1 else many or what + 's'}"


def _short(text: str) -> str:
    """One line of somebody else's text, cut so it can't push the page onto a second sheet."""
    text = " ".join(text.split())
    return text if len(text) <= 45 else text[:44] + "…"


def money(deals: Iterable[Deal]) -> str:
    """The deals' own amounts added up, naming how many have none."""
    totals: Counter[str] = Counter()
    none = 0
    for d in deals:
        if d.amount is None or d.amount <= 0:
            none += 1
        else:
            totals[d.currency or "USD"] += d.amount
    known = " + ".join(f"${n:,}" if c == "USD" else f"{c} {n:,}" for c, n in sorted(totals.items()))
    if not known:
        return "no amount in the CRM"
    return known + (f", and {none} with no amount in the CRM" if none else "")


# --- CRM records ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fix:
    """One thing a cleanup did. A blank was filled, a value corrected, or a duplicate merged; `unsure` when the CRM
    has not been asked yet whether it did."""

    day: date
    what: str  # merged, blank, corrected or unsure
    object: str
    record_id: str


@dataclass
class Fixes:
    all: list[Fix] = field(default_factory=list)
    none: str = ""  # why there can be none
    why: str = ""  # why something may be missing


def fixes(conn: sqlite3.Connection, tenant: str, crm: str) -> Fixes:
    """Everything the cleanups of this CRM fixed and nobody put back, ever: the one count that this page and the results
    screen (`cli/totals.py`) both show."""
    runs = {r["run_id"]: r for r in conn.execute("SELECT * FROM crm_write_runs WHERE tenant = ? AND crm = ? AND status "
                                                 "!= 'previewed'", (tenant, crm))}  # fmt: skip
    # What a file brought in is new to the CRM, not something in it that was put right.
    loads = {r[0] for r in conn.execute("SELECT run_id FROM crm_loads WHERE tenant = ?", (tenant,))}
    if not runs.keys() - loads:
        return Fixes(none=f"no cleanup has been applied to the {'files' if crm == 'csv' else 'CRM'} yet")
    out = Fixes()
    saved = crm != "csv" and conn.execute("SELECT settings FROM integrations WHERE tenant = ? AND provider = ?",
                                          (tenant, wb.provider_name(crm))).fetchone()  # fmt: skip
    settings = json.loads(saved["settings"]) if saved else {}
    saved = saved or crm == "csv"  # only a cleanup changes files, so every change there is a fix
    if not saved:
        out.why = "write-back was disconnected, so fixes can't be told from lead scores and owners"
    # shortcut: a score or owner field renamed since then counts as a fix; keep its role in the journal when one is.
    routine = {settings.get("score_field"), settings.get("owner_field"), *OWNERS[crm]}

    def undos(run: str) -> tuple[str, int]:
        """The first write this run goes back to, and how many undos later it is."""
        n = 0
        while (before := runs[run]["undo_of"]) in runs:
            run, n = before, n + 1
        return run, n

    # What was sent for each field, oldest first. An undo that worked marks the row it put back `undone`: that is out.
    sent: dict[tuple[str, ...], list[tuple[str, int, sqlite3.Row]]] = defaultdict(list)
    for r in conn.execute("SELECT * FROM crm_writes WHERE tenant = ? AND crm = ? AND status IN ('written', 'sending')",
                          (tenant, crm)):  # fmt: skip
        if saved and r["run_id"] in runs and r["field"] not in routine:
            first, n = undos(r["run_id"])
            if first in loads:
                continue
            sent[first, r["object"], r["record_id"], r["field"]].append((r["at"], n, r))
    for rows in sent.values():
        rows.sort(key=lambda x: x[:2])
        *_, (_, undone, last) = rows
        fix = next((r for _, n, r in reversed(rows) if n % 2 == 0), None)  # a write, or an undo that was itself undone
        if fix is None or (undone % 2 and last["status"] != "sending"):
            continue
        what = "unsure" if last["status"] == "sending" else "blank" if fix["before"] is None else "corrected"
        out.all.append(Fix(local_day(fix["at"]), what, fix["object"], fix["record_id"]))
    out.all += [Fix(local_day(r["at"]), "merged" if r["status"] == "merged" else "unsure", r["object"], r["merge_id"])
                for r in conn.execute("SELECT * FROM crm_merges WHERE tenant = ? AND crm = ? AND status IN ('merged', "
                                      "'merged_check', 'sending')", (tenant, crm))]  # fmt: skip
    return out


def _fixed(conn: sqlite3.Connection, tenant: str, crm: str, month: Month) -> tuple[Figure, str]:
    """How many records were fixed that month, and what was done to them."""
    found = fixes(conn, tenant, crm)
    if found.none:
        return Figure(None, found.none), ""
    mine = [f for f in found.all if month.has(f.day)]
    did = Counter(f.what for f in mine)
    why = [found.why, to_check(did["unsure"])]
    return partial(len({(f.object, f.record_id) for f in mine if f.what != "unsure"}), "; ".join(filter(None, why))), (
        f"{_count(did['merged'], 'duplicate')} merged, {_count(did['blank'], 'blank')} filled, "
        f"{_count(did['corrected'], 'value')} corrected")


def to_check(n: int) -> str:
    return f"{_count(n, 'more change')} still to be checked in the CRM" if n else ""


# --- outreach ------------------------------------------------------------------------------------------------------


@dataclass
class _Outreach:
    contacted: dict[str, date]  # person -> the first day we reached out
    said: dict[str, dict[str, set[date]]]  # yes, no or meeting -> person -> each day it was said
    gaps: list[str]  # why answers may be missing


def _outreach(conn: sqlite3.Connection, tenant: str, month: Month, now: datetime) -> _Outreach:
    contacted: dict[str, date] = {}
    said: dict[str, dict[str, set[date]]] = defaultdict(lambda: defaultdict(set))
    recent: set[str] = set()  # who could have answered this month, by where the answer would arrive
    drafted: set[str] = set()
    opens = month.first - TIE

    def reached(person: str, day: date, where: str = "") -> None:
        contacted[person] = min(day, contacted.get(person, day))
        if where and opens <= day < month.after:
            recent.add(where)

    for r in conn.execute("SELECT to_sha256, provider, at, status FROM email_sends WHERE tenant = ? AND status IN "
                          "('sent', 'drafted') AND message_id NOT LIKE 'email-test.%'", (tenant,)):  # fmt: skip
        if r["status"] == "sent":
            reached(r["to_sha256"], local_day(r["at"]), r["provider"])
        else:
            drafted.add(r["to_sha256"])
    for r in conn.execute("SELECT to_sha256, channel, event, at FROM outreach_log WHERE tenant = ?", (tenant,)):
        if (r["channel"], r["event"]) == ("linkedin", "sent"):
            reached(r["to_sha256"], local_day(r["at"]), "linkedin")
        elif r["channel"] == "phone" and r["event"] in ("no_answer", "replied"):  # each call is logged as it is made
            reached(r["to_sha256"], local_day(r["at"]))
    # The log holds the first of each answer, `outreach_answers` every one since it was added, and email_events the
    # opt-outs a mail provider reported.
    for r in conn.execute("SELECT to_sha256, event, at FROM outreach_log WHERE tenant = ? UNION SELECT to_sha256, "
                          "event, at FROM outreach_answers WHERE tenant = ? UNION SELECT to_sha256, 'stop', at FROM "
                          "email_events WHERE tenant = ? AND kind IN ('unsubscribe', 'complaint')",
                          (tenant,) * 3):  # fmt: skip
        for meaning in MEANS.get(r["event"], ()):
            said[meaning][r["to_sha256"]].add(local_day(r["at"]))
    needed = stamp(month.end if month.over(now) else now - metrics.FRESH)
    unread = sorted(w for w in recent if by_hand.last_mark(conn, tenant, w, mail.REPLIES_CHECKED) < needed)
    since = "the month ended" if month.over(now) else "last week"
    gaps = [f"nobody has marked {' and '.join(unread)} replies checked since {since}"] if unread else []
    unsent = {p for p in drafted - contacted.keys() if any(opens <= d < month.after for d in said["yes"][p])}
    if unsent:
        gaps.append(f"{_count(len(unsent), 'more yes', 'more yeses')} came after an email left as a draft, and nobody "
                    "knows if it was sent")  # fmt: skip
    return _Outreach(contacted, said, gaps)


def _meetings(o: _Outreach, month: Month, left_out: list[str]) -> Figure:
    booked = {p: max(d for d in days if month.has(d)) for p, days in o.said["meeting"].items()
              if any(map(month.has, days))}  # fmt: skip
    ours = {p for p, day in booked.items() if o.contacted.get(p, date.max) <= day}
    if len(booked) > len(ours):
        left_out.append(f"{_count(len(booked) - len(ours), 'meeting')} with people we have no record of contacting "
                        "first")  # fmt: skip
    return partial(len(ours), "; ".join(o.gaps)) if o.contacted else _no_outreach(o)


def _no_outreach(o: _Outreach) -> Figure:
    return Figure(None, "; ".join(o.gaps) or "no outreach is recorded yet")


# --- deals ---------------------------------------------------------------------------------------------------------


def _owner(accounts: Mapping[str, Mapping[str, Any]], key: str) -> str:
    """The account a merged one now belongs to, as far as the copy still holds it."""
    seen = {key}
    while key in accounts and (into := accounts[key]["merged_into"]) in accounts and into not in seen:
        key = str(into)
        seen.add(key)
    return key


@dataclass(frozen=True)
class _Yes:
    day: date
    back: date  # the first day from then on they took it back, or date.max
    contacted: bool  # by us, by that day
    one_company: bool


@dataclass
class _Crm:
    accounts: Mapping[str, Mapping[str, Any]]
    deals: Mapping[str, Sequence[Mapping[str, Any]]]  # by the account they belong to now
    yeses: Mapping[str, Sequence[_Yes]]  # by account
    unknown: int  # people who said yes lately and aren't in the CRM


def _joined(o: _Outreach, tables: Mapping[str, Rows], month: Month) -> _Crm:
    accounts = {a["account_id"]: a for a in tables["accounts"]}
    works_at: dict[str, set[str]] = defaultdict(set)
    for c in tables["contacts"]:
        if c["account_id"] in accounts:
            works_at[c["email_hash"]].add(_owner(accounts, c["account_id"]))
    deals: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for d in tables["opportunities"]:
        deals[_owner(accounts, d["account_id"])].append(d)
    yeses: dict[str, list[_Yes]] = defaultdict(list)
    for person, days in o.said["yes"].items():
        for day in days:
            back = min((d for d in o.said["no"].get(person, ()) if d >= day), default=date.max)
            yes = _Yes(day, back, o.contacted.get(person, date.max) <= day, len(works_at[person]) == 1)
            for account in works_at[person]:
                yeses[account].append(yes)
    unknown = sum(any(month.first - TIE <= d < month.after for d in days) and not works_at[p]
                  for p, days in o.said["yes"].items())  # fmt: skip
    return _Crm(accounts, deals, yeses, unknown)


def _deal(crm: _Crm, account: str, d: Mapping[str, Any]) -> Deal:
    return Deal(d["opp_id"], _short(crm.accounts[account]["name"] or "Unnamed company"), d["amount"],
                d["outcome"] or "open", d.get("currency"))  # fmt: skip


def _biggest(deals: list[Deal]) -> list[Deal]:
    return sorted(deals, key=lambda d: (-(d.amount or 0), d.company, d.key))


@dataclass
class _Found:
    opened: list[Deal] = field(default_factory=list)
    won: list[Deal] = field(default_factory=list)
    undated: int = 0  # ours and won, with no day to put the win on
    hidden: int = 0  # listed with no stage to compare, so nobody can tell whether it moved
    why_not: dict[str, str] = field(default_factory=dict)  # deal id -> why it isn't ours


def _not_ours(yeses: Sequence[_Yes], made: date, taken: Callable[[date], bool]) -> str:
    """Why a deal opened that day can't be put down to any of these yeses, or empty when it can."""
    yeses = [y for y in yeses if timedelta(0) < made - y.day <= TIE]
    if not yeses:
        return "not opened in the 90 days after a yes"
    yeses = [y for y in yeses if y.contacted]
    if not yeses:
        return "after a yes from someone we have no record of contacting first"
    yeses = [y for y in yeses if made < y.back]
    if not yeses:
        return "opened after they said no or asked us to stop"
    yeses = [y for y in yeses if y.one_company]
    if not yeses:
        return "after a yes from someone the CRM lists at two companies"
    if taken(made - timedelta(1)) or all(taken(y.day) for y in yeses):
        return "at a company that already had a deal"
    return ""


def _deals(crm: _Crm, month: Month) -> _Found:
    """The deals opened, and those won, this month at companies that told us they were interested."""
    out = _Found()
    for account, yeses in crm.yeses.items():
        deals = crm.deals.get(account, ())
        # Kept by day: thousands of deals can sit on one catch-all company.
        taken = functools.cache(functools.partial(_any_already, deals))
        for d in deals:
            made, closed = crm_day(d["created_at"]), crm_day(d["closed_at"])
            is_new, is_won = month.has(made), d["outcome"] == "won" and month.has(closed)
            undated = d["outcome"] == "won" and closed is None
            if made is None:
                out.why_not[d["opp_id"]] = "with no created date in the CRM"
            elif is_new or is_won or undated:
                why = _not_ours(yeses, made, taken)
                if not why:
                    deal = _deal(crm, account, d)
                    out.opened += [deal] * is_new
                    out.won += [deal] * is_won
                    out.undated += undated
                elif is_new or is_won:
                    out.why_not[d["opp_id"]] = why
    return out


def _any_already(deals: Rows, day: date) -> bool:
    return any(_already(d, day) for d in deals)


def _already(d: Mapping[str, Any], day: date) -> bool:
    """Whether this deal made the company a customer, or was still open, on that day."""
    made, closed = crm_day(d["created_at"]), crm_day(d["closed_at"])
    if made is not None and made > day:
        return False
    return d["outcome"] != "lost" or closed is None or closed >= day


def _listed(conn: sqlite3.Connection, tenant: str, crm: str) -> Rows | str:
    """The quiet and lost deals the missed-revenue list has named, as they were when it first did."""
    if crm == "csv":
        return "a deal in a file has no lasting id to follow"
    rows = conn.execute("SELECT * FROM revenue_listed WHERE tenant = ? AND crm = ? AND kind IN ('quiet', 'lost')",
                        (tenant, crm)).fetchall()  # fmt: skip
    return rows or "no list of quiet and lost deals has been made yet"


def _revived(crm: _Crm, listed: Rows, month: Month, found: _Found) -> list[Deal]:
    """Listed deals that are moving again after a yes this month, and not already counted as new or won."""
    was: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in listed:
        was[row["record_id"]].append(row)
    out, counted = [], {d.key for d in found.opened + found.won}
    for account, yeses in crm.yeses.items():
        for d in crm.deals.get(account, ()):
            closed = crm_day(d["closed_at"]) if d["outcome"] == "won" else None
            ways = [(y.day, r) for r in was[d["opp_id"]] for y in yeses
                    if y.contacted and y.one_company and timedelta(0) < y.day - local_day(r["listed_at"]) <= TIE
                    and (y.back == date.max if closed is None else y.day < closed < y.back)]  # fmt: skip
            # shortcut: the CRM copy has no date for a change of stage, so the move may have come before the yes; use
            # the date once the sync reads stage history.
            now = [r for day, r in ways if month.has(day)]
            if d["opp_id"] in counted:
                continue
            if now and d["outcome"] != "lost" and any(
                    r["outcome"] != d["outcome"] or r["stage"] not in (d["stage"], HIDDEN) for r in now):  # fmt: skip
                found.why_not.pop(d["opp_id"], None)
                out.append(_deal(crm, account, d))
            elif now and d["outcome"] != "lost" and any(r["stage"] == HIDDEN for r in now):
                found.hidden += 1
            elif now:
                found.why_not[d["opp_id"]] = "quiet or lost, with a new yes, but not moving yet"
            elif month.has(closed) and any(day < month.first for day, _ in ways):
                found.why_not[d["opp_id"]] = "won after a yes in an earlier month: make that month's page again"
    return _biggest(out)


# --- tests ---------------------------------------------------------------------------------------------------------


def _tests(decisions: Rows, month: Month) -> list[Test]:
    """Each test the Engine concluded this month, in plain words. The verdict is the Engine's; nothing is worked out."""
    out = []
    for d in decisions:
        if d["status"] != "concluded" or not month.has(date.fromisoformat(d["ended"])):
            continue
        res, arms = d["results"], {a["id"]: a for a in d["prereg"]["arms"]}
        names = {k: _short(a.get("description") or f"Version {k}") for k, a in arms.items()}
        tried = res["lift"]["arm"]
        control = next(k for k, a in arms.items() if a["role"] == "control")
        outcome, sure = res["outcome"], res["confidence"] in PROVEN
        unsafe = res["guardrails_ok"] is False
        # The version the verdict is about, then the one it is measured against.
        a, b = (tried, control) if unsafe or outcome == "win" else (control, tried)
        won = False
        if unsafe:
            verdict = f"Dropped: too many bounces, complaints or opt-outs for “{names[a]}”"
        elif outcome == "inconclusive":
            verdict = f"No clear winner between “{names[a]}” and “{names[b]}”"
        elif res["per_arm"][a].get("guardrails_ok") is False:  # the Engine's own check covers only the versions tried
            verdict = f"No winner: “{names[a]}” did better, with too many bounces, complaints or opt-outs"
        elif not sure:
            verdict = f"Early lead, not proven: “{names[a]}”"
        else:
            verdict, won = f"Winner: “{names[a]}”", True
        hit, base = engine_link.counted(d["prereg"]["primary_metric"])
        (a_hit, a_base), (b_hit, b_base) = ((res["per_arm"][k][hit], res["per_arm"][k][base]) for k in (a, b))
        detail = (f"{a_hit:,} {hit.replace('_', ' ')} from {a_base:,} {base.replace('_', ' ')}, against {b_hit:,} from "
                  f"{b_base:,} for “{names[b]}”")  # fmt: skip
        if d.get("provenance") == "manual" and not d.get("verified_by"):
            detail += ". These counts were typed in and nobody has checked them"
        out.append(Test(d["channel"], verdict, f"finished {_day(date.fromisoformat(d['ended']))}. {detail}", won))
    return sorted(out, key=lambda t: not t.winner)


# --- the report ----------------------------------------------------------------------------------------------------


def build(conn: sqlite3.Connection, tenant: str, crm: str, month: Month, now: datetime, *,
          copy: tuple[Mapping[str, Rows], datetime] | str, decisions: Rows | str) -> Report:  # fmt: skip
    """`copy` is the CRM copy's accounts, contacts and opportunities and when they were read, and `decisions` the
    Engine's tests; either is a sentence saying why when there is none."""
    left_out: list[str] = []
    fixed, changes = _fixed(conn, tenant, crm, month)
    o = _outreach(conn, tenant, month, now)
    meetings = _meetings(o, month, left_out)
    found, back = _Found(), list[Deal]()
    crm_read = None if isinstance(copy, str) else copy[1]
    if isinstance(copy, str) or not o.contacted:
        new_deals = won_deals = revived = Figure(None, copy) if isinstance(copy, str) else _no_outreach(o)
    else:
        tables, read = copy
        joined = _joined(o, tables, month)
        found = _deals(joined, month)
        why = list(o.gaps)
        if read < min(month.end, now - metrics.FRESH):
            why.append(f"the CRM was last read on {_day(read)}")
        listed = _listed(conn, tenant, crm)
        if isinstance(listed, str):
            revived = Figure(None, listed)
        else:
            back = _revived(joined, listed, month, found)
            hid = [f"{found.hidden:,} more may have moved: the list didn't keep the stage"] if found.hidden else []
            revived = partial(len(back), "; ".join(why + hid))
        new_deals = partial(len(found.opened), "; ".join(why))
        if found.undated:
            why.append(f"{found.undated:,} more won with no close date in the CRM")
        won_deals = partial(len(found.won), "; ".join(why))
        left_out += [f"{_count(n, 'deal')} {reason}" for reason, n in Counter(found.why_not.values()).items()]
        if joined.unknown:
            left_out.append(f"{_count(joined.unknown, 'yes', 'yeses')} from people who aren't in the CRM")
    if isinstance(decisions, str):
        winners, tests, running = Figure(None, decisions), [], 0
    else:
        tests = _tests(decisions, month)
        winners = Figure(sum(t.winner for t in tests))
        running = sum(d["status"] == "running" for d in decisions)
    return Report(month, now, fixed, changes, meetings, revived, back, new_deals, _biggest(found.opened),
                  won_deals, _biggest(found.won), winners, tests, running, left_out, crm_read)  # fmt: skip


def _day(at: datetime | date) -> str:
    at = at.astimezone().date() if isinstance(at, datetime) else at
    return f"{at:%B} {at.day}, {at.year}"


STYLE = """
*{box-sizing:border-box}
body{font:15px/1.45 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#1d2733;background:#fff;
max-width:800px;margin:0 auto;padding:28px 20px}
h1{font-size:26px;margin:0}h2{font-size:16px;margin:22px 0 4px}p{margin:4px 0}
.when,.why,footer{color:#566270;font-size:13px}.made-up{background:#8a1c1c;color:#fff;padding:8px 12px;font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(220px,45%),1fr));gap:10px;margin:18px 0}
.tile{border:1px solid #d5dbe1;border-radius:8px;padding:12px}.tile b{display:block;font-size:26px;line-height:1.2}
.tile b.none{font-size:17px;color:#566270;padding:5px 0}ul{margin:4px 0;padding-left:20px}li{margin:3px 0}
.lists{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr));gap:0 24px}
footer{border-top:1px solid #d5dbe1;margin-top:22px;padding-top:10px}
@media print{@page{margin:11mm}body{padding:0;font-size:11.5px;line-height:1.35;max-width:none}h1{font-size:21px}
h2{font-size:13.5px;margin:12px 0 2px}.tiles{grid-template-columns:repeat(3,1fr);margin:10px 0}.tile{padding:8px}
.tile b{font-size:21px}.tile b.none{font-size:14px}.lists{grid-template-columns:1fr 1fr}li{margin:1px 0}
.when,.why,footer{font-size:10.5px}footer{margin-top:10px;padding-top:6px}}
"""


HOW = """A new deal counts only when it was opened 1 to 90 days after someone at that company, whom we had contacted,
said yes to hearing more or booked a meeting, and the company had no other deal. A revived deal was on the
missed-revenue list, then someone there said yes, and it has moved since it was listed, maybe before their yes. This
can't prove our message was a reason."""
NOT = """Amounts are the ones typed into the CRM. “Not measured” means nobody has checked, not zero. Lead scores and
owner changes don't count as fixes."""


def _tile(label: str, f: Figure, more: str = "") -> str:
    kind = ' class="none"' if f.value is None else ""
    note = "; ".join(x for x in (more if f.value else "", f.why) if x)
    return (f'<div class="tile">{html.escape(label)}<b{kind}>{f}</b>'
            f'<span class="why">{html.escape(note[:1].upper() + note[1:])}</span></div>')  # fmt: skip


def _list(items: Sequence[str], what: str, shown: int = SHOWN) -> str:
    more = [f"And {len(items) - shown} more {what}"] if len(items) > shown else []
    return "<ul>" + "".join(f"<li>{html.escape(x)}</li>" for x in [*items[:shown], *more]) + "</ul>" if items else ""


def to_html(r: Report, name: str, *, made_up: bool = False) -> str:
    """The page: self-contained, loads nothing, and made to print on one sheet."""
    title = f"{name}: results for {r.month.first:%B %Y}"
    so_far = "" if r.month.over(r.now) else "The month isn't over, so these numbers can still grow. "
    read = f" The CRM was last read on {_day(r.crm_read)}." if r.crm_read else ""
    new = [f"{d.company}: {money([d])}, {d.state}" for d in r.deals]
    won = [f"{d.company}: {money([d])}" for d in r.won_deals]
    back = [f"{d.company}: {money([d])}, {d.state}" for d in r.revived_deals]
    tests = [f"{t.verdict}, {t.channel}: {t.detail}." for t in r.tests]
    parts = [
        '<p class="made-up">Made-up data: these are not real results.</p>' if made_up else "",
        f"<h1>{html.escape(title)}</h1>",
        f'<p class="when">{so_far}Made on {_day(r.now)}.{read}</p><div class="tiles">',
        _tile("CRM records fixed", r.fixed, r.changes),
        _tile("Meetings with people we contacted", r.meetings, "each person counted once"),
        _tile("New deals after our outreach", r.new_deals, money(r.deals)),
        _tile("Of our deals, won this month", r.won, money(r.won_deals)),
        _tile("Quiet or lost deals revived", r.revived, money(r.revived_deals)),
        _tile("Winning messages found", r.winners),
        "</div>",
        '<div class="lists">',
        *(f"<div><h2>{title}</h2>{_list(items, title.lower())}</div>" for title, items in (
            ("New deals", new), ("Deals won", won), ("Deals revived", back),
            ("Seen, but not counted as ours", r.left_out)) if items),
        "</div>",
        "<h2>Which messages worked</h2>" + _list(tests, "tests", TESTS) if tests else "",
        f"<p>Tests still running: {r.running}. A result shows once a test is finished.</p>" if r.running else "",
        f"<footer><p>{html.escape(HOW)}</p><p>{html.escape(NOT)}</p></footer>",
    ]  # fmt: skip
    return (f'<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width='
            f'device-width,initial-scale=1"><title>{html.escape(title)}</title><style>{STYLE}</style></head><body>\n'
            + "\n".join(p for p in parts if p) + "\n</body></html>\n")  # fmt: skip


def month_of(text: str, now: datetime) -> Month:
    """`2026-12`, or the last whole month when empty. ValueError for one that hasn't started."""
    today = now.astimezone().date()
    if not text:
        return Month((today.replace(day=1) - timedelta(days=1)).replace(day=1))
    try:
        first = datetime.strptime(text, "%Y-%m").replace(tzinfo=UTC).date()
    except ValueError:
        first = date.max
    if len(text) != 7 or not date(2000, 1, 1) <= first <= today:
        raise ValueError("write the month like 2026-12, and not one that hasn't started")
    return Month(first)
