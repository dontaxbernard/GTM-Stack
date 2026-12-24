"""One month of results for a business's owner: what was fixed in the CRM, what our outreach brought in, which messages
won their test and the meetings booked. Counts only what the records tie to our work, and changes nothing.

A number nobody measured is None ("Not measured"), never 0. One that may still be too low is "At least".

    records fixed     records write-back changed and that were not put back, and duplicates it merged; lead scores are
                      left out, since writing a score fixes nothing
    meetings          people we had already contacted, who booked one this month
    new deals         a deal opened this month, 1 to 90 days after someone at that company, already contacted by us,
                      said they were interested. Not when the company was already a customer or had a deal open, and not
                      on the same day, since nothing says which came first
    won               those same deals, once the CRM says they are won, in the month they closed
    deals revived     deals on the missed-revenue list as quiet or lost, where someone at that company, contacted by us,
                      said they were interested this month, 1 to 90 days after the deal was listed, and the deal has
                      moved since it was listed. The CRM copy has no date for a move, so it may have come first
    tests             the GTM Engine's own verdicts. A lead it isn't at least fairly sure of is no winner

Money is the CRM's own deal amount. Days are those of the computer GTM Stack runs on.
"""

from __future__ import annotations

import html
import json
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from gtm_stack import crm_writeback as wb
from gtm_stack import email_sending as mail
from gtm_stack.data import engine_link
from gtm_stack.email_sending.suppression import stamp
from gtm_stack.outbound import by_hand, metrics

TIE = timedelta(days=90)  # a deal opened longer than this after the interest isn't put down to it
SHOWN = 5  # deals listed by name, so the page stays one page
TESTS = 3  # and tests, which take three lines each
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


def _count(n: int, what: str) -> str:
    return f"{n:,} {what}{'' if n == 1 else 's'}"


def _short(text: str) -> str:
    """One line of somebody else's text, cut so it can't push the page onto a second sheet."""
    text = " ".join(text.split())
    return text if len(text) <= 45 else text[:44] + "…"


def money(deals: Iterable[Deal]) -> str:
    """The deals' own amounts added up, naming how many have none."""
    amounts = [d.amount for d in deals]
    known = [a for a in amounts if a is not None and a > 0]
    if not known:
        return "no amount in the CRM" if amounts else "$0"
    none = len(amounts) - len(known)
    return f"${sum(known):,}" + (f", and {none} with no amount in the CRM" if none else "")


# --- CRM records ---------------------------------------------------------------------------------------------------


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone())


def _fixed(conn: sqlite3.Connection, tenant: str, crm: str, month: Month) -> tuple[Figure, str]:
    """How many records were fixed, and what was done to them."""
    if crm == "csv":
        return Figure(None, "CSV files are read, never changed"), ""
    if not conn.execute("SELECT 1 FROM crm_write_runs WHERE tenant = ? AND crm = ? AND kind = 'write' AND status != "
                        "'previewed'", (tenant, crm)).fetchone():  # fmt: skip
        return Figure(None, "no cleanup has been applied to the CRM yet"), ""
    why = []
    saved = conn.execute("SELECT settings FROM integrations WHERE tenant = ? AND provider = ?",
                         (tenant, wb.provider_name(crm))).fetchone()  # fmt: skip
    score = json.loads(saved["settings"]).get("score_field") if saved else None
    if not saved:
        why.append("write-back was disconnected, so changed values can't be told from lead scores")
    fixed: set[tuple[str, str]] = set()
    did: Counter[str] = Counter()
    # shortcut: a score field renamed since then counts as a fix; keep the field's role in the journal when one does.
    for r in conn.execute("SELECT w.* FROM crm_writes w JOIN crm_write_runs r ON r.tenant = w.tenant AND r.run_id = "
                          "w.run_id WHERE w.tenant = ? AND w.crm = ? AND r.kind = 'write' AND w.status IN ('written', "
                          "'sending')", (tenant, crm)):  # fmt: skip
        if why or not month.has(local_day(r["at"])) or (r["object"], r["field"]) == ("accounts", score):
            continue
        if r["status"] == "sending":
            did["unsure"] += 1
            continue
        fixed.add((r["object"], r["record_id"]))
        did["blank" if r["before"] is None else "corrected"] += 1
    if _has(conn, "crm_merges"):
        for r in conn.execute("SELECT * FROM crm_merges WHERE tenant = ? AND crm = ? AND status IN ('merged', "
                              "'merged_check', 'sending')", (tenant, crm)):  # fmt: skip
            if month.has(local_day(r["at"])):
                if r["status"] == "merged":
                    fixed.add(("accounts", r["merge_id"]))
                did["merged" if r["status"] == "merged" else "unsure"] += 1
    if did["unsure"]:
        why.append(f"{_count(did['unsure'], 'more change')} still to be checked in the CRM")
    return partial(len(fixed), "; ".join(why)), (
        f"{_count(did['merged'], 'duplicate')} merged, {_count(did['blank'], 'blank')} filled, "
        f"{_count(did['corrected'], 'value')} corrected")


# --- outreach ------------------------------------------------------------------------------------------------------


@dataclass
class _Outreach:
    contacted: dict[str, date]  # person -> the first day we reached out
    said: dict[str, dict[str, set[date]]]  # event -> person -> each day it was logged
    unread: str  # why answers may be missing, or empty


def _outreach(conn: sqlite3.Connection, tenant: str, month: Month, now: datetime) -> _Outreach:
    contacted: dict[str, date] = {}
    said: dict[str, dict[str, set[date]]] = defaultdict(lambda: defaultdict(set))
    recent: set[str] = set()  # who could have answered this month, by where the answer would arrive
    opens = month.first - TIE

    def reached(person: str, day: date, where: str = "") -> None:
        contacted[person] = min(day, contacted.get(person, day))
        if where and opens <= day < month.after:
            recent.add(where)

    for r in conn.execute("SELECT to_sha256, provider, at FROM email_sends WHERE tenant = ? AND status = 'sent' AND "
                          "message_id NOT LIKE 'email-test.%'", (tenant,)):  # fmt: skip
        reached(r["to_sha256"], local_day(r["at"]), r["provider"])
    for r in conn.execute("SELECT * FROM outreach_log WHERE tenant = ?", (tenant,)):
        person, day, event = r["to_sha256"], local_day(r["at"]), r["event"]
        if (r["channel"], event) == ("linkedin", "sent"):
            reached(person, day, "linkedin")
        elif r["channel"] == "phone" and event in ("no_answer", "replied"):  # each call is logged as it is made
            reached(person, day)
        said[event][person].add(day)
    needed = stamp(month.end if month.over(now) else now - metrics.FRESH)
    unread = sorted(w for w in recent if by_hand.last_mark(conn, tenant, w, mail.REPLIES_CHECKED) < needed)
    since = "the month ended" if month.over(now) else "last week"
    return _Outreach(contacted, said, f"nobody has marked {' and '.join(unread)} replies checked since {since}"
                     if unread else "")  # fmt: skip


def _meetings(o: _Outreach, month: Month, left_out: list[str]) -> Figure:
    booked = {p: max(d for d in days if month.has(d)) for p, days in o.said["meeting"].items()
              if any(map(month.has, days))}  # fmt: skip
    ours = {p for p, day in booked.items() if o.contacted.get(p, date.max) <= day}
    if len(booked) > len(ours):
        left_out.append(f"{_count(len(booked) - len(ours), 'meeting')} with people we have no record of contacting "
                        "first")  # fmt: skip
    if not o.contacted:
        return Figure(None, "no outreach is recorded yet")
    return partial(len(ours), o.unread)


# --- deals ---------------------------------------------------------------------------------------------------------


def _owner(accounts: Mapping[str, Mapping[str, Any]], key: str) -> str:
    """The account a merged one now belongs to, as far as the copy still holds it."""
    seen = {key}
    while key in accounts and (into := accounts[key]["merged_into"]) in accounts and into not in seen:
        key = str(into)
        seen.add(key)
    return key


@dataclass
class _Crm:
    accounts: Mapping[str, Mapping[str, Any]]
    deals: Mapping[str, Sequence[Mapping[str, Any]]]  # by the account they belong to now
    keen: Mapping[str, set[tuple[date, date]]]  # account -> the days someone said yes, and took it back


def _joined(o: _Outreach, tables: Mapping[str, Rows]) -> _Crm:
    accounts = {a["account_id"]: a for a in tables["accounts"]}
    works_at: dict[str, set[str]] = defaultdict(set)
    for c in tables["contacts"]:
        if c["account_id"] in accounts:
            works_at[c["email_hash"]].add(_owner(accounts, c["account_id"]))
    deals: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for d in tables["opportunities"]:
        deals[_owner(accounts, d["account_id"])].append(d)
    keen: dict[str, set[tuple[date, date]]] = defaultdict(set)
    for person, days in o.said["interested"].items():
        if len(works_at[person]) != 1:  # someone at two companies ties neither one's deals to us
            continue
        no = {d for e in ("stop", "not_interested") for d in o.said[e].get(person, ())}
        keen[next(iter(works_at[person]))] |= {(day, min((d for d in no if d >= day), default=date.max)) for day in days
                                               if o.contacted.get(person, date.max) <= day}  # fmt: skip
    return _Crm(accounts, deals, keen)


def _deal(crm: _Crm, account: str, d: Mapping[str, Any]) -> Deal:
    return Deal(d["opp_id"], _short(crm.accounts[account]["name"] or "Unnamed company"), d["amount"],
                d["outcome"] or "open")  # fmt: skip


def _biggest(deals: list[Deal]) -> list[Deal]:
    return sorted(deals, key=lambda d: (-(d.amount or 0), d.company, d.key))


def _deals(crm: _Crm, month: Month, left_out: list[str]) -> tuple[list[Deal], list[Deal]]:
    """The deals opened, and those won, this month at companies that told us they were interested."""
    opened, won = [], []
    why: Counter[str] = Counter()
    for account, days in crm.keen.items():
        taken = {day for day, _ in days if any(_already(d, day) for d in crm.deals.get(account, ()))}
        for d in crm.deals.get(account, ()):
            made = crm_day(d["created_at"])
            is_new, is_won = month.has(made), d["outcome"] == "won" and month.has(crm_day(d["closed_at"]))
            if made is None:
                why["with no created date in the CRM"] += 1
            if made is None or not (is_new or is_won):
                continue
            before = [day for day, back in days if timedelta(0) < made - day <= TIE and made < back]
            if not before:
                why["not opened in the 90 days after they said they were interested"] += 1
                continue
            if taken.issuperset(before):  # never because of this deal: it was made after each of those days
                why["at companies that already had a deal"] += 1
                continue
            deal = _deal(crm, account, d)
            opened += [deal] * is_new
            won += [deal] * is_won
    left_out += [f"{_count(n, 'deal')} {reason}" for reason, n in why.items()]
    return _biggest(opened), _biggest(won)


def _already(d: Mapping[str, Any], day: date) -> bool:
    """Whether this deal made the company a customer, or was still open, on the day they said yes."""
    made, closed = crm_day(d["created_at"]), crm_day(d["closed_at"])
    if made is not None and made > day:
        return False
    return d["outcome"] != "lost" or closed is None or closed >= day


def _listed(conn: sqlite3.Connection, tenant: str, crm: str) -> Rows | str:
    """The quiet and lost deals the missed-revenue list has named, as they were when it first did."""
    if crm == "csv":
        return "a deal in a file has no lasting id to follow"
    rows: Rows = []
    if _has(conn, "revenue_listed"):
        rows = conn.execute("SELECT * FROM revenue_listed WHERE tenant = ? AND crm = ? AND kind IN ('quiet', 'lost')",
                            (tenant, crm)).fetchall()  # fmt: skip
    return rows or "no list of quiet and lost deals has been made yet"


def _revived(crm: _Crm, listed: Rows, month: Month, counted: set[str],
             left_out: list[str]) -> tuple[list[Deal], str]:  # fmt: skip
    """Listed deals that are moving again after a yes this month, and why some may be missing. `counted` are deals the
    page already credits."""
    was: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for row in listed:
        was[row["record_id"]].append(row)
    out, still, unheard = [], 0, 0
    for account, days in crm.keen.items():
        for d in crm.deals.get(account, ()):
            closed = crm_day(d["closed_at"]) if d["outcome"] == "won" else None
            ways = [row for row in was[d["opp_id"]] for day, back in days
                    if month.has(day) and timedelta(0) < day - local_day(row["listed_at"]) <= TIE
                    and (back == date.max if closed is None else day < closed < back)]  # fmt: skip
            if d["opp_id"] in counted:
                continue
            if not ways:
                # shortcut: a person's second yes on one channel isn't logged, so theirs after the listing can't be
                # seen; log each one by day when deals often come back through the same person.
                unheard += any(day <= local_day(r["listed_at"]) for r in was[d["opp_id"]] for day, _ in days)
                continue
            if d["outcome"] == "lost" or all((r["stage"], r["outcome"]) == (d["stage"], d["outcome"]) for r in ways):
                still += 1
                continue
            out.append(_deal(crm, account, d))
    if still:
        left_out.append(f"{_count(still, 'quiet or lost deal')} where someone is interested again, but the deal hasn't "
                        "moved")  # fmt: skip
    return _biggest(out), (f"{_count(unheard, 'listed deal')} had a yes before being listed, and a second yes isn't "
                           "logged") if unheard else ""  # fmt: skip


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
        if unsafe:
            verdict = f"Dropped: too many bounces, complaints or opt-outs for “{names[a]}”"
        elif outcome == "inconclusive":
            verdict = f"No clear winner: “{names[a]}”"
        elif sure:
            verdict = f"Winner: “{names[a]}”"
        else:
            verdict = f"Early lead, not proven: “{names[a]}”"
        hit, base = engine_link.counted(d["prereg"]["primary_metric"])
        (a_hit, a_base), (b_hit, b_base) = ((res["per_arm"][k][hit], res["per_arm"][k][base]) for k in (a, b))
        detail = (f"{a_hit:,} {hit.replace('_', ' ')} from {a_base:,} {base.replace('_', ' ')}, against {b_hit:,} from "
                  f"{b_base:,} for “{names[b]}”")  # fmt: skip
        if d.get("provenance") == "manual" and not d.get("verified_by"):
            detail += ". These counts were typed in and nobody has checked them"
        out.append(Test(d["channel"], verdict, detail, sure and not unsafe and outcome != "inconclusive"))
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
    opened: list[Deal] = []
    won: list[Deal] = []
    back: list[Deal] = []
    crm_read = None if isinstance(copy, str) else copy[1]
    if isinstance(copy, str) or not o.contacted:
        new_deals = won_deals = revived = Figure(None, copy if isinstance(copy, str) else "no outreach is recorded yet")
    else:
        tables, read = copy
        joined = _joined(o, tables)
        opened, won = _deals(joined, month, left_out)
        why = [o.unread] if o.unread else []
        if read < min(month.end, now - metrics.FRESH):
            why.append(f"the CRM was last read on {_day(read)}")
        new_deals, won_deals = (partial(len(x), "; ".join(why)) for x in (opened, won))
        listed = _listed(conn, tenant, crm)
        if isinstance(listed, str):
            revived = Figure(None, listed)
        else:
            back, unheard = _revived(joined, listed, month, {d.key for d in opened + won}, left_out)
            revived = partial(len(back), "; ".join([*why, unheard] if unheard else why))
    if isinstance(decisions, str):
        winners, tests, running = Figure(None, decisions), [], 0
    else:
        tests = _tests(decisions, month)
        winners = Figure(sum(t.winner for t in tests))
        running = sum(d["status"] == "running" for d in decisions)
    return Report(month, now, fixed, changes, meetings, revived, back, new_deals, opened, won_deals, won,
                  winners, tests, running, left_out, crm_read)  # fmt: skip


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
said they were interested, and the company had no other deal then. A revived deal was on the missed-revenue list, then
someone there said they were interested, and it has moved since it was listed. That shows the order things happened in,
not that our message was the only reason."""
NOT = """Amounts are the ones typed into the CRM, shown as dollars. “Not measured” means nobody has checked, not zero.
Meetings count each person once, the first time they booked. Lead scores don't count as fixes."""


def _tile(label: str, f: Figure, more: str = "") -> str:
    kind = ' class="none"' if f.value is None else ""
    note = "; ".join(x for x in (more if f.value else "", f.why) if x)
    return (f'<div class="tile">{html.escape(label)}<b{kind}>{f}</b>'
            f'<span class="why">{html.escape(note[:1].upper() + note[1:])}</span></div>')  # fmt: skip


def _list(items: Sequence[str], what: str, shown: int = SHOWN) -> str:
    more = [f"And {len(items) - shown} more {what}"] if len(items) > shown else []
    return "<ul>" + "".join(f"<li>{html.escape(x)}</li>" for x in [*items[:shown], *more]) + "</ul>" if items else ""


def to_html(r: Report, name: str, *, made_up: bool = False) -> str:
    """The page: self-contained, loads nothing, and prints on one sheet."""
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
        _tile("Meetings with people we contacted", r.meetings),
        _tile("New deals from our outreach", r.new_deals, money(r.deals)),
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
