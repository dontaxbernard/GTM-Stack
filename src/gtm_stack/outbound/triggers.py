"""Which companies to contact first, from what changed there lately: a purchase, a new order system, an empty territory.

A person (or an assistant) writes down each change they see on a public page, one row each. `add` keeps the rows in the
business's own database, `rank` adds up the points and `to_html` writes the page. Points say where customers are more
likely to be slipping away. They are the owner's judgment, from research on other companies, and prove nothing about
this one.

A change earns points when all of these hold:

- it happened less than 12 months ago, and the row has its date
- a page shows it (`Source URL`), and someone opened that page in the last 7 days: a people database alone is often
  wrong about who left and when
- nobody has ruled it out

Changes are of five sorts, and only the highest in each sort counts. Changes with one cause count once. A company is
one to contact at 5 points from two sorts, with one change worth 3. The numbers are the settings below.
"""

from __future__ import annotations

import calendar
import html
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import crm
from gtm_stack.crm import person_ids
from gtm_stack.email_sending.suppression import stamp
from gtm_stack.outbound import buy_gate as gate

# The bar (`_group`) and what may count. Change them here and in docs/triggers.md; a test compares the two.
PASS_AT, SORTS, STRONG = 5, 2, 3  # points, sorts of change, and the points one of them must be worth
CLOSE_AT = 3  # worth finding out more
LATELY = timedelta(days=365)  # a change this old no longer counts
LOOKED = timedelta(days=7)  # a page opened longer ago may have changed
OPEN_FOR = timedelta(days=60)  # a sales job open this long isn't being filled
TERRITORIES = 2  # with a job open that long
COMPLAINTS = 3  # before service trouble is a pattern
LONG_TIME = 5  # years, for one rep leaving to count


class UnknownCompany(ValueError):
    """The website isn't in the trigger database; the message says so."""


@dataclass(frozen=True)
class Kind:
    sort: str
    points: int
    label: str
    why: str
    check: str  # the usual false alarm


BOUGHT, OPENED, SYSTEM, LEADER = "bought a company", "new site or line", "system switch", "new leader"
JOB, HIRE, REP, SERVICE = "sales job open", "sales hire", "rep left", "service trouble"
PRICE, NONE = "price increase", "none"
LONG, JOBS = "sales job open 60 days", "sales jobs open 60 days"  # worked out from the rows for JOB
EXPANSION, SYSTEMS, GAP = "Expansion", "Systems", "Sales gap"
LEADERSHIP, RISK = "Leadership", "Customer risk"
KINDS = {
    BOUGHT: Kind(EXPANSION, 3, "Bought or merged with another company", "Some customers leave after a merger.",
                 "Is the company they bought still run separately?"),
    OPENED: Kind(EXPANSION, 2, "Opened a new site, product line or sister company", "Attention moves to what is new.",
                 "Is it open yet, or only announced?"),
    SYSTEM: Kind(SYSTEMS, 3, "Switched its order, accounting or customer system",
                 "Orders get lost while a system is new.", "Is it a new system, or only a new look on the website?"),
    JOBS: Kind(GAP, 3, "Sales jobs open 60 days or more in two or more territories",
               "Nobody clearly owns those customers.", "Is it the same job in each place, and not one for growth?"),
    LONG: Kind(GAP, 2, "Sales job open 60 days or more", "Nobody clearly owns those customers.",
               "Is the job replacing someone, or added for growth?"),
    JOB: Kind(GAP, 1, "Sales job open", "Someone may have left.", "Is the job replacing someone, or added for growth?"),
    HIRE: Kind(GAP, 1, "New salesperson", "Their customers are new to them.", "Did they replace someone?"),
    REP: Kind(GAP, 1, "A rep of five years or more left", "Their customers may follow, or go quiet.",
              "Has a colleague already taken over those customers?"),
    LEADER: Kind(LEADERSHIP, 2, "New owner, president or sales leader", "Someone new is more open to change.",
                 "Is the person new, or only the title?"),
    SERVICE: Kind(RISK, 2, "Three or more service complaints", "Unhappy customers look for another supplier.",
                  "Are they about one bad week?"),
    PRICE: Kind(RISK, 1, "Raised prices", "Price makes customers compare.", "Did every rival raise prices too?"),
}  # fmt: skip
WRITTEN = (*(k for k in KINDS if k not in (LONG, JOBS)), NONE)  # what a row may say
FIELDS = {
    "account": gate.LEAD["account"], "website": gate.LEAD["website"], "kind": ("trigger",),
    "happened": ("happenedon",), "seen": ("seenon",), "url": ("sourceurl",), "what": ("whatwesaw",),
    "who": ("who",), "years": ("yearsthere",), "out": ("ruledout",), "cause": ("cause",),
}  # fmt: skip
MAY_MISS = frozenset({"who", "years", "out", "cause"})
FIRST, CHECK, WAIT, DONE = "Contact first", "Check first", "Wait", "Already contacted"
BAR = f"{PASS_AT} points from {SORTS} sorts of change, one of them worth {STRONG}"
GROUPS = {
    FIRST: f"At least {BAR}.",
    CHECK: "On hold, or close. Settle what is written under each one before you contact them.",
    WAIT: "Nothing strong enough yet.",
    DONE: "They come back up when something new is recorded.",
}


def span(text: str) -> tuple[date, date] | None:
    """The first and last day a date can mean: a month is all of its days."""
    if (first := gate.day(text)) is None:
        return None
    return first, first if text.count("-") == 2 else first.replace(day=calendar.monthrange(first.year, first.month)[1])


def _site(cell: str) -> str:
    """The first of the company's own websites in a cell, or ""."""
    return next((s for part in cell.replace(",", " ").replace(";", " ").split() for s in gate.sites(part)), "")


def _wrong(row: gate.Line, today: date) -> str:
    """What is wrong with a row, or ""."""
    kind, seen, happened = _plain(row["kind"]), gate.day(row["seen"]), span(row["happened"])
    if not row["account"]:
        return "no company name"
    if not _site(row["website"]):
        return "no website of the company's own"
    if kind not in WRITTEN:
        return f"Trigger must be one of: {', '.join(WRITTEN)}"
    if seen is None or row["seen"].count("-") != 2 or seen > today + timedelta(days=1):  # they may be a time zone ahead
        return "Seen On isn't a past day written like 2026-12-31"
    if row["happened"] and (happened is None or happened[0] > seen):
        return "Happened On isn't a day or month before Seen On, written like 2026-12-31 or 2026-12"
    if row["url"] and not (row["url"].casefold().startswith(("https://", "http://")) and crm.domain(row["url"])):
        return "Source URL isn't a page's address (https://...)"
    if kind != NONE and not row["what"]:
        return "What We Saw is empty"
    if kind == REP and not row["who"]:
        return "Who is empty: give the job or territory of the rep who left, so two can be told apart"
    if kind == SERVICE and not row["who"]:
        return "Who is empty: say which complaint, in a few words, so three can be told apart"
    if row["years"] and not (row["years"].isdecimal() and int(row["years"]) <= 70):
        return "Years There isn't a whole number of years"
    return ""


def _plain(text: str) -> str:
    return " ".join(text.casefold().split())


def read(path: Path, today: date) -> list[dict[str, Any]]:
    """A file's rows, ready for `add`. One bad row refuses the whole file, so none of it is kept by half. The message
    has row numbers, never a value."""
    out: dict[tuple[str, ...], dict[str, Any]] = {}
    rows: dict[tuple[str, ...], int] = {}
    bad = []
    for row in gate.read(path, FIELDS, optional=MAY_MISS):
        if why := _wrong(row, today):
            bad.append(f"row {row.number}: {why}")
            continue
        kind = _plain(row["kind"])
        key = (_site(row["website"]), kind, row["url"], _plain(row["who"]) if kind in (REP, JOB, SERVICE) else "")
        if key in out:
            bad.append(f"row {row.number}: the same company, trigger, page and Who as row {rows[key]}; keep one")
            continue
        rows[key] = row.number
        out[key] = {
            "site": key[0], "kind": kind, "source_url": key[2], "who": key[3], "who_shown": row["who"],
            "account": row["account"], "happened_on": row["happened"], "seen_on": row["seen"], "what": row["what"],
            "years_there": int(row["years"]) if row["years"] else None, "ruled_out": row["out"],
            "cause": _plain(row["cause"]),
        }  # fmt: skip
    if bad:
        more = f"; and {len(bad) - 10} more" if len(bad) > 10 else ""
        raise crm.ImportFailed("bad_file", f"{path.name}: nothing was added. {'; '.join(bad[:10])}{more}")
    return list(out.values())


def add(conn: sqlite3.Connection, tenant: str, rows: Iterable[Mapping[str, Any]], now: datetime) -> tuple[int, int]:
    """Keep the rows, and return how many were new or changed and how many were left out because the database has a
    later look at the same page. The caller commits."""
    kept = late = 0
    for r in rows:
        n = conn.execute(
            "INSERT INTO trigger_sightings (tenant, site, kind, source_url, who, who_shown, account, happened_on, "
            "seen_on, what, years_there, ruled_out, cause, added_at) VALUES (:tenant, :site, :kind, "
            ":source_url, :who, :who_shown, :account, :happened_on, :seen_on, :what, :years_there, "
            ":ruled_out, :cause, :now) "
            "ON CONFLICT (tenant, site, kind, source_url, who) DO UPDATE SET account = excluded.account, "
            "who_shown = excluded.who_shown, "
            # Another date on the same page is another change, so it is new again to someone who called before it.
            "added_at = CASE WHEN happened_on = excluded.happened_on THEN added_at ELSE excluded.added_at END, "
            "happened_on = excluded.happened_on, seen_on = excluded.seen_on, what = excluded.what, "
            "years_there = excluded.years_there, ruled_out = excluded.ruled_out, "
            "cause = excluded.cause WHERE excluded.seen_on >= seen_on",
            {**r, "tenant": tenant, "now": stamp(now)}).rowcount  # fmt: skip
        kept, late = kept + n, late + (not n)
    return kept, late


def mark(conn: sqlite3.Connection, tenant: str, website: str, now: datetime, *,
         contacted: date | None = None, held: str = "", alone: date | None = None) -> None:  # fmt: skip
    """Note that a company was contacted, is on hold and why, or is to be left alone; none undoes another. With none
    of them, all are undone. The caller commits."""
    # shortcut: a person says who was contacted; read it from the send and by-hand logs once those keep the website.
    site = _site(website)
    if not conn.execute("SELECT 1 FROM trigger_sightings WHERE tenant = ? AND site = ?", (tenant, site)).fetchone():
        raise UnknownCompany(f"no company with the website {website!r} is in the trigger database")
    if not contacted and not held and not alone:
        conn.execute("DELETE FROM trigger_accounts WHERE tenant = ? AND site = ?", (tenant, site))
        return
    conn.execute("INSERT INTO trigger_accounts (tenant, site, contacted_on, contact_noted_at, held_why, "
                 "left_alone_on) VALUES (?, ?, ?, ?, ?, ?) "
                 "ON CONFLICT (tenant, site) DO UPDATE SET "
                 "contacted_on = coalesce(excluded.contacted_on, contacted_on), "
                 "contact_noted_at = coalesce(excluded.contact_noted_at, contact_noted_at), "
                 "held_why = coalesce(excluded.held_why, held_why), "
                 "left_alone_on = coalesce(excluded.left_alone_on, left_alone_on)",
                 (tenant, site, contacted and contacted.isoformat(), contacted and stamp(now),
                  held or None, alone and alone.isoformat()))  # fmt: skip


def forget(conn: sqlite3.Connection, tenant: str) -> int:
    """Delete the changes seen on the LinkedIn page of anyone who asked to be erased or left alone."""
    asked = {r[0] for r in conn.execute("SELECT id_sha256 FROM stopped_ids WHERE tenant = ? AND kind = 'linkedin'",
                                        (tenant,))}  # fmt: skip
    pages = {r[0] for r in conn.execute("SELECT source_url FROM trigger_sightings WHERE tenant = ?", (tenant,))}
    gone = [(tenant, p) for p in pages if asked & {person_ids.digest(i) for i in person_ids.of([("linkedin", p)])}]
    with conn:
        conn.executemany("DELETE FROM trigger_sightings WHERE tenant = ? AND source_url = ?", gone)
    return len(gone)


@dataclass(frozen=True)
class Change:
    """One thing that earned points, with the latest page that shows it."""

    kind: str
    happened_on: str
    url: str
    what: str
    added_at: str
    cause: str


@dataclass
class Company:
    site: str
    account: str
    looked: str  # the last day anyone looked
    changes: list[Change] = field(default_factory=list)
    check: list[str] = field(default_factory=list)  # may earn points once a person settles it
    watch: list[str] = field(default_factory=list)  # earns more later, if it goes on
    could: int = 0  # more points, if all of that is settled
    contacted: str = ""
    noted: str = ""  # when that was written down
    held: str = ""  # why it is on hold
    group: str = WAIT

    @property
    def points(self) -> int:
        return _total(self.changes)

    @property
    def latest(self) -> str:
        return max((c.happened_on for c in self.changes), default="")


def _ends(text: str) -> tuple[date, date]:
    """`span` of a day the database holds. `read` lets in only days that can be read; any other would be too old to
    count."""
    return span(text) or (date.min, date.min)


def _open(r: Mapping[str, Any]) -> timedelta:
    """How long a sales job was open when someone last looked."""
    return date.fromisoformat(r["seen_on"]) - _ends(r["happened_on"])[1]


def _events(rows: Iterable[Mapping[str, Any]]) -> list[Change]:
    """What the rows show, before the rules on sorts and causes."""
    out, long, bad = [], [], []
    for r in rows:
        kind = r["kind"]
        if kind == SERVICE:
            bad.append(r)
            continue
        if kind == JOB and _open(r) >= OPEN_FOR:
            kind = LONG
            long.append(r)
        out.append((kind, r))
    if len({r["who"] for r in long} - {""}) >= TERRITORIES:
        out.append((JOBS, max(long, key=_when)))
    if len({r["who"] for r in bad}) >= COMPLAINTS:
        out.append((SERVICE, max(bad, key=_when)))
    return [Change(k, r["happened_on"], r["source_url"], r["what"], r["added_at"], r["cause"]) for k, r in out]


def _when(r: Mapping[str, Any]) -> str:
    return str(r["happened_on"])


def _counted(events: Iterable[Change]) -> list[Change]:
    """The highest in each sort, and one for each cause. Of equals, the latest, and one with a cause of its own."""
    out: list[Change] = []
    events = sorted(events, key=lambda x: x.happened_on, reverse=True)
    for x in sorted(events, key=lambda x: (-KINDS[x.kind].points, bool(x.cause))):
        if not any(KINDS[x.kind].sort == KINDS[y.kind].sort or (x.cause and x.cause == y.cause) for y in out):
            out.append(x)
    return out


def _total(changes: Iterable[Change]) -> int:
    return sum(KINDS[x.kind].points for x in changes)


def _weigh(c: Company, rows: Sequence[Mapping[str, Any]], today: date) -> None:
    """Fill in what counts, what may count once a person settles it, and what will count for more later."""
    sure, unsure = [], []
    for r in rows:
        years = r["years_there"]
        if r["kind"] == NONE or (r["happened_on"] and today - _ends(r["happened_on"])[0] >= LATELY):
            continue
        if r["kind"] == REP and years is not None and years < LONG_TIME:
            continue
        lacks = [x for x, has in (("the date", r["happened_on"]), ("a page that shows it", r["source_url"]),
                                  ("how many years they were there", r["kind"] != REP or years is not None)) if not has]
        todo = [f"find {' and '.join(lacks)}"] if lacks else []
        if r["source_url"] and today - date.fromisoformat(r["seen_on"]) > LOOKED:
            todo.append(f"open the page again, last opened on {_day(r['seen_on'])}")
        if todo:
            unsure.append((r, " and ".join(todo)))
        else:
            sure.append(r)
    settled = {(r["kind"], r["who"]) for r in sure}
    unsure = [(r, todo) for r, todo in unsure if (r["kind"], r["who"]) not in settled]
    c.check = sorted({": ".join(filter(None, (r["who_shown"], r["what"].rstrip("."), todo))) for r, todo in unsure})
    c.changes = _counted(_events(sure))
    # At best: a job with no date has been open long enough, and a rep was there long enough.
    best = [{**r, "happened_on": r["happened_on"] or (date.fromisoformat(r["seen_on"]) - OPEN_FOR).isoformat()}
            for r, _ in unsure]  # fmt: skip
    c.could = _total(_counted(_events([*sure, *best]))) - c.points
    soon = {_day((_ends(r["happened_on"])[1] + OPEN_FOR).isoformat()) for r in sure
            if r["kind"] == JOB and _open(r) < OPEN_FOR}  # fmt: skip
    c.watch = [f"a sales job is open: counts for more if it is still there on {d}" for d in sorted(soon)]
    if 0 < (some := len({r["who"] for r in sure if r["kind"] == SERVICE})) < COMPLAINTS:
        c.watch.append(f"service complaints count from {COMPLAINTS}; seen so far: {some}")


def rank(conn: sqlite3.Connection, tenant: str, today: date) -> tuple[list[Company], int]:
    """Every company, the ones to contact first at the top, and how many are left alone and so not listed."""
    by_site: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in conn.execute("SELECT * FROM trigger_sightings WHERE tenant = ? ORDER BY site, seen_on, happened_on",
                          (tenant,)):  # fmt: skip
        by_site[r["site"]].append(r)
    marks = {r["site"]: r for r in conn.execute("SELECT * FROM trigger_accounts WHERE tenant = ?", (tenant,))}
    out, alone = [], 0
    for site, every in by_site.items():
        noted = marks.get(site)
        if noted and noted["left_alone_on"]:
            alone += 1
            continue
        c = Company(site, every[-1]["account"], every[-1]["seen_on"], contacted=(noted and noted["contacted_on"]) or "",
                    noted=(noted and noted["contact_noted_at"]) or "",
                    held=(noted and noted["held_why"]) or "")  # fmt: skip
        _weigh(c, [r for r in every if not r["ruled_out"]], today)
        c.group = _group(c)
        out.append(c)
    order = {g: n for n, g in enumerate(GROUPS)}
    out.sort(key=lambda c: c.account.casefold())
    out.sort(key=lambda c: (c.points, c.could, c.latest), reverse=True)
    out.sort(key=lambda c: order[c.group])
    return out, alone


def news(c: Company) -> bool:
    """Something that counts was recorded after someone wrote down that they were contacted."""
    return bool(c.contacted) and any(x.added_at > c.noted for x in c.changes)


def _passes(c: Company) -> bool:
    return c.points >= PASS_AT and len(c.changes) >= SORTS and any(KINDS[x.kind].points >= STRONG for x in c.changes)


def _group(c: Company) -> str:
    if c.contacted and not news(c):
        return DONE
    if c.held:
        return CHECK
    if _passes(c):
        return FIRST
    return CHECK if c.points + c.could >= CLOSE_AT else WAIT


def notes(c: Company) -> list[str]:
    """What else to know about a company, for the list and the page."""
    return [*([f"new since you contacted them on {_day(c.contacted)}"] if news(c) else []),
            *([f"on hold: {c.held}"] if c.held else []),
            *([f"not enough yet: it takes {BAR}"] if c.group == CHECK and not _passes(c) else []), *c.check, *c.watch]


def _day(text: str) -> str:
    """`2026-11-14` as "November 14, 2026", and `2026-11` as "November 2026"."""
    first = _ends(text)[0]
    return f"{first:%B} {f'{first.day}, ' if text.count('-') == 2 else ''}{first.year}"


STYLE = """
*{box-sizing:border-box}
body{font:16px/1.5 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#1d2733;background:#fff;
max-width:820px;margin:0 auto;padding:28px 20px}
h1{font-size:27px;margin:0}h2{font-size:20px;margin:34px 0 0}h3{font-size:18px;margin:0}p{margin:4px 0}
a{color:#14539a}.soft{color:#566270;font-size:14px}
.co{border-top:1px solid #d5dbe1;padding:14px 0}
.top{display:flex;justify-content:space-between;gap:12px;align-items:baseline}
.pts{white-space:nowrap;font-weight:600}ul{margin:6px 0;padding-left:20px}li{margin:6px 0}
.made-up{background:#8a1c1c;color:#fff;padding:8px 12px;font-weight:600}
footer{border-top:1px solid #d5dbe1;margin-top:30px;padding-top:10px}
"""
SHOWN = 100  # companies of one group on the page; the CSV file has them all


def _card(c: Company) -> str:
    e = html.escape
    lines = []
    for x in c.changes:
        kind = KINDS[x.kind]
        ask = kind.check[0].lower() + kind.check[1:]
        lines.append(f"<li><b>{e(kind.label)}</b>, {_day(x.happened_on)}. {e(x.what.rstrip('.'))}. "
                     f'<a href="{e(x.url)}" rel="noreferrer">See the page</a><br>'
                     f'<span class="soft">{kind.why} Before you call: {ask}</span></li>')  # fmt: skip
    lines += [f"<li>{e(n[0].upper() + n[1:])}</li>" for n in notes(c)]
    points = f"{c.points} point{'' if c.points == 1 else 's'}"
    return (f'<div class="co"><div class="top"><h3>{e(c.account)}</h3><span class="pts">{points}</span></div>'
            f'<p class="soft"><a href="https://{e(c.site)}" rel="noreferrer">{e(c.site)}</a>, last looked at on '
            f"{_day(c.looked)}</p><ul>{''.join(lines)}</ul></div>")  # fmt: skip


def to_html(found: Sequence[Company], today: date, *, made_up: bool = False) -> str:
    """The page: it loads nothing from anywhere, and names companies, so it stays in the out folder."""
    many = Counter(c.group for c in found)
    parts = [
        '<p class="made-up">Made-up companies: this is practice data.</p>' if made_up else "",
        "<h1>Who to contact first</h1>",
        f'<p class="soft">{_day(today.isoformat())}. {len(found)} compan{"y" if len(found) == 1 else "ies"} watched, '
        f"{many[FIRST]} to contact first.</p>",
    ]
    for group, about in GROUPS.items():
        if not many[group]:
            continue
        parts.append(f'<h2>{group} ({many[group]})</h2><p class="soft">{about}</p>')
        these = [c for c in found if c.group == group]
        if group in (WAIT, DONE):
            names = [html.escape(c.account) + (f" ({c.points})" if c.points else "") for c in these[:SHOWN]]
            parts.append(f"<p>{', '.join(names)}</p>")
        else:
            parts += [_card(c) for c in these[:SHOWN]]
        if many[group] > SHOWN:
            parts.append(f'<p class="soft">And {many[group] - SHOWN} more in the CSV file.</p>')
    parts.append('<footer><p class="soft">Points show where customers are more likely to be slipping away. They are '
                 "our judgment and prove nothing: only a company's own invoices can. Only changes of the last 12 "
                 "months, on a page opened in the last 7 days, are counted.</p></footer>")  # fmt: skip
    return ('<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width='
            f'device-width,initial-scale=1"><title>Who to contact first</title><style>{STYLE}</style></head><body>\n'
            + "\n".join(p for p in parts if p) + "\n</body></html>\n")  # fmt: skip
