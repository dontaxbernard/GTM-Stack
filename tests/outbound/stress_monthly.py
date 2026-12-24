"""Random months for the owner's results page, each checked against a second, plainer reading of the same rules.

    python tests/outbound/stress_monthly.py 1000000        four processes, a line per finished part, then the totals

One run is one made-up business's month: up to 4 companies, 5 people and 6 deals, with dates crowded onto the edges
that matter (midnight, the first and last of the month, the same day, day 90 and 91), other businesses' rows mixed in,
broken dates, blank amounts, merged companies and hostile names. The page is built and its numbers must equal
`expected`, which goes deal by deal over the raw events and shares no code with `outbound.monthly`. A seed always makes
the same month, so a failure can be run again by its number.
"""

import hashlib
import html
import json
import multiprocessing
import os
import random
import re
import sys
import time
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

if __name__ == "__main__":  # run as a script: the same folders pytest puts on the path
    sys.path[:0] = [str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parents[2] / "src")]

from gtm_stack.data.sample_data import email_hash
from gtm_stack.outbound import monthly
from tests.outbound.monthly_world import LISTED, MERGES, World

ZONES = ("UTC", "America/Los_Angeles", "Asia/Kolkata", "Pacific/Auckland", "America/St_Johns", "Pacific/Kiritimati")
MONTHS = (date(2026, 12, 1), date(2026, 3, 1), date(2024, 2, 1), date(2026, 11, 1), date(2026, 9, 1))
ANSWERS = ("interested", "interested", "interested", "meeting", "not_interested", "stop")
PEOPLE = [f"p{n}@firm.example" for n in range(5)]
HASHES = [email_hash(p) for p in PEOPLE]
NAMES = ("Birch", "", "<script>alert(1)</script>", "A&B \"Tile\"", "x" * 300, "  two\n lines ", "Ünïcode 株式会社", "</li></ul>")
BROKEN = ("", "soon", "0001-01-01T00:00:01Z", "9999-12-31T23:59:59Z", "2026-02-30", "1900-01-01T00:00:00Z",
          "2026-13-01T00:00:00Z", "0000-00-00T00:00:00Z", "12/05/2026", " ")  # fmt: skip
TABLES = ("email_sends", "outreach_log", "outreach_answers", "email_events", "integration_events", "integrations", "crm_writes", "crm_write_runs",
          "crm_merges", "revenue_listed")  # fmt: skip
Case = dict[str, Any]


def _at(day: date, zone: ZoneInfo, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)


def _text(at: datetime) -> str:
    return f"{at.astimezone(UTC):%Y-%m-%dT%H:%M:%S}.000Z"


def make(seed: int) -> Case:
    """Everything one month's page is built from: random rows, and in 7 of 10 also a deal that nearly is, or is, ours."""
    r = random.Random(seed)
    hard = seed % 4 == 0  # pushes on what cracked before: broken dates everywhere and most companies merged
    zone = ZoneInfo(ZONES[seed // 1000 % len(ZONES)])  # one zone per thousand: changing it is slow
    first = r.choice(MONTHS)
    after = (first + timedelta(days=32)).replace(day=1)
    said: list[date] = []  # days already used, so others can land beside them

    def day() -> date:
        near = r.choice([first, after, after - timedelta(days=1), *said[-6:]])
        step = r.choice((0, 0, 0, 1, 1, -1, 2, 3, 7, -7, 14, 30, -30, 89, 90, 91, -89, -90, -91, r.randint(-200, 60)))
        said.append(near + timedelta(days=step))
        return said[-1]

    def stamp() -> str:
        h, m = r.choice(((0, 0), (0, 1), (23, 59), (12, 0), (r.randrange(24), r.randrange(60))))
        d = day()
        return _text(_at(d, ZoneInfo("UTC"), 0) if r.random() < 0.1 else _at(d, zone, h, m))

    def crm_stamp() -> str:
        return r.choice(BROKEN) if r.random() < (0.4 if hard else 0.04) else r.choice((stamp(), f"{day()}T00:00:00Z"))

    firms = [f"c{n}" for n in range(r.randint(1, 4))]
    merged = r.random() < (0.9 if hard else 0.3)
    accounts = [{"account_id": f, "name": r.choice(NAMES),
                 "merged_into": r.choice([*firms, "gone", None]) if merged and r.random() < 0.5 else None}
                for f in firms]  # fmt: skip
    contacts = [{"account_id": r.choice(firms) if r.random() < 0.95 else "gone", "email_hash": h}
                for h in HASHES for _ in range(r.choice((0, 1, 1, 1, 1, 2)))]  # fmt: skip
    deals = []
    for n in range(r.choice((0, 1, 1, 2, 2, 3, 6))):
        outcome = r.choice((None, None, "won", "won", "lost"))
        deals.append({"opp_id": f"d{n}", "account_id": r.choice(firms) if r.random() < 0.97 else "gone",
                      "stage": r.choice(("demo", "proposal")), "outcome": outcome,
                      "amount": r.choice((None, 0, -5, 100, 100, 2500, 10**12)),
                      "currency": r.choice((None, None, None, "USD", "CAD")), "created_at": crm_stamp(),
                      "closed_at": crm_stamp() if outcome or r.random() < 0.1 else None})  # fmt: skip

    def ours() -> str:
        return "acme" if r.random() < 0.93 else "other"

    sends = [(ours(), f"email-test.{n}" if r.random() < 0.05 else f"m{n}", r.choice(("gmail", "gmail", "outlook")),
              stamp(), r.choice(HASHES), r.choice(("sent", "sent", "sent", "sent", "drafted", "failed", "sending")))
             for n in range(r.choice((0, 1, 2, 3, 5)))]  # fmt: skip
    log: dict[tuple[str, ...], tuple[str, ...]] = {}
    for _ in range(r.choice((0, 1, 2, 3, 5, 9))):
        channel = r.choice(("email", "email", "linkedin", "phone"))
        event = r.choice(("interested", "interested", "interested", "meeting", "meeting", "sent", "no_answer", "replied",
                          "accepted", "shown", "stop", "not_interested"))  # fmt: skip
        did = (ours(), r.choice(HASHES), channel, event, stamp())
        log[(*did[:4], did[4] if event == "no_answer" else "")] = did
    again = {(ours(), r.choice(HASHES), r.choice(("email", "email", "linkedin", "phone")), r.choice(ANSWERS), stamp())
             for _ in range(r.choice((0, 0, 1, 2, 4)))}  # fmt: skip
    reported = [(ours(), r.choice(HASHES), r.choice(("unsubscribe", "complaint", "reply", "bounce_hard")), stamp())
                for _ in range(r.choice((0, 0, 0, 1, 2)))]  # fmt: skip
    now = _at(r.choice((after, after, after, first + timedelta(days=r.randint(0, 27)),
                        after + timedelta(days=r.randint(0, 40)))), zone, r.choice((0, 12)), 30).astimezone(UTC)
    marks = [("acme" if r.random() < 0.95 else "other", w, stamp()[:19] + "Z") for w in ("gmail", "outlook", "linkedin")
             if r.random() < 0.3]  # fmt: skip
    if r.random() < 0.6:
        marks += [("acme", w, f"{now:%Y-%m-%dT%H:%M:%S}Z") for w in ("gmail", "outlook", "linkedin")]
    crm = r.choice(("hubspot", "hubspot", "hubspot", "salesforce", "csv"))
    runs = [("acme" if n < 5 else "other", f"r{n}", crm if r.random() < 0.9 else "salesforce",
             f"r{n - r.choice((1, 1, 2))}" if n > 1 and r.random() < 0.6 else None,
             r.choice(("applied", "applied", "applied", "stopped", "previewed")))
            for n in range(r.choice((0, 1, 2, 4, 6)))]  # fmt: skip
    writes, merges = {}, {}
    for t, run, c, _, _ in runs:
        for _ in range(r.choice((0, 1, 3, 6))):
            w = (t, run, c, r.choice(("accounts", "accounts", "contacts")), f"c{r.randrange(2)}",
                 r.choice(("gtm_score", "phone", "phone", "city", "hubspot_owner_id", "OwnerId")), r.choice((None, "old")),
                 r.choice(("written", "written", "written", "sending", "failed", "undone", "planned")), stamp())  # fmt: skip
            writes[w[:6]] = w
        for n in range(r.choice((0, 0, 1, 3))):
            merges[t, run, n] = (t, run, c, n, "keep", f"x{r.randrange(5)}-{n}", r.choice((
                "merged", "merged", "merged", "merged_check", "sending", "failed", "declined", "planned")), stamp())
    listed: dict[tuple[str, ...], tuple[str | None, ...]] = {}
    for d in deals:
        for _ in range(r.choice((0, 1, 1, 2))):
            key = (ours(), crm if r.random() < 0.95 else "salesforce", str(d["opp_id"]),
                   r.choice(("quiet", "quiet", "lost", "new_lead")))  # fmt: skip
            listed[key] = (*key, stamp(), r.choice(("demo", "proposal", "see the record")), r.choice((None, None, "lost")))

    def noon(d: date) -> str:
        return _text(_at(d, zone))

    def near(d: date) -> str:
        return noon(d + timedelta(days=r.choice((-1, 0, 1))))

    def in_crm(d: date) -> str:
        return noon(d) if r.random() < 0.5 else f"{d}T00:00:00Z"

    if r.random() < 0.7:  # reached, then yes, then a deal, each a few days (or 0, or 90) after the last
        who, firm, step = r.choice(HASHES), r.choice(firms), (0, 1, 1, 2, 5, 10, 89, 90, 91)
        contacts = [x for x in contacts if x["email_hash"] != who] + [{"account_id": firm, "email_hash": who}]
        if r.random() < 0.8:
            deals = [d for d in deals if d["account_id"] != firm]
            log = {k: v for k, v in log.items() if v[1] != who}
        made = r.choice((first, after - timedelta(days=1), first + timedelta(days=r.randint(0, 27))))
        yes = made - timedelta(days=r.choice(step))
        sends.append(("acme", "story", "gmail", noon(yes - timedelta(days=r.choice((0, 0, 1, 3, -1)))), who, "sent"))
        log["acme", who, "email", "interested", ""] = ("acme", who, "email", "interested", noon(yes))
        twist = r.random()
        if twist < 0.15:
            no = r.choice(("stop", "not_interested"))
            log["acme", who, "phone", no, ""] = ("acme", who, "phone", no, near(made))
        elif twist < 0.3:
            deals.append({"opp_id": "before", "account_id": firm, "stage": "demo", "outcome": "lost", "amount": 50,
                          "created_at": noon(yes - timedelta(days=60)), "closed_at": near(yes)})  # fmt: skip
        elif twist < 0.4:
            bought = near(yes + timedelta(days=1))
            deals.append({"opp_id": "between", "account_id": firm, "stage": "demo", "outcome": r.choice(("won", "lost")),
                          "amount": 50, "created_at": bought, "closed_at": near(made)})  # fmt: skip
        elif twist < 0.45:
            contacts.append({"account_id": r.choice(firms), "email_hash": who})
        elif twist < 0.65:
            log["acme", who, "phone", "meeting", ""] = ("acme", who, "phone", "meeting", near(r.choice((yes, first, after))))
        elif twist < 0.7:
            sends = [(*s[:5], "drafted") if s[4] == who else s for s in sends]
        elif twist < 0.8:
            reported.append(("acme", who, r.choice(("unsubscribe", "complaint")), near(made)))
        elif twist < 0.9:  # taken back long ago, then the same answer again, as the log and the history keep it
            log["acme", who, "email", "interested", ""] = ("acme", who, "email", "interested",
                                                           noon(yes - timedelta(days=r.choice((2, 100)))))  # fmt: skip
            again |= {("acme", who, "email", "interested", noon(yes)),
                      ("acme", who, "email", "not_interested", noon(yes - timedelta(days=r.choice((0, 1)))))}
        elif twist < 0.95:  # opened, listed as quiet, a second yes, and moving again, all in one month
            again.add(("acme", who, "email", "interested", noon(made + timedelta(days=2))))
            listed["acme", crm, "story", "quiet"] = ("acme", crm, "story", "quiet", noon(made), "demo", None)
        old = r.random() < 0.5
        won = r.random() < 0.5
        deals.append({"opp_id": "story", "account_id": firm, "stage": "proposal", "outcome": "won" if won else None,
                      "amount": r.choice((None, 700)), "created_at": in_crm(made - timedelta(days=300 * old)),
                      "closed_at": (r.choice(BROKEN) if r.random() < 0.1 else in_crm(made + timedelta(
                          days=r.choice(step)))) if won else None})  # fmt: skip
        if r.random() < 0.2:  # another person's yes, and a deal in another currency
            deals.append({**deals[-1], "opp_id": "abroad", "account_id": "c9", "outcome": None, "currency": "CAD"})
            accounts.append({"account_id": "c9", "name": "Abroad", "merged_into": None})
            other = r.choice([h for h in HASHES if h != who])
            contacts = [x for x in contacts if x["email_hash"] != other] + [{"account_id": "c9", "email_hash": other}]
            sends.append(("acme", "story-2", "gmail", noon(yes), other, "sent"))
            log["acme", other, "email", "interested", ""] = ("acme", other, "email", "interested", noon(yes))
        if old:
            seen = noon(yes - timedelta(days=r.choice(step)))
            listed["acme", crm, "story", "quiet"] = ("acme", crm, "story", "quiet", seen, r.choice(("demo", "demo",
                                                     "proposal", "see the record")), None)  # fmt: skip
    tests = [_test(r, n, day()) for n in range(r.choice((0, 0, 1, 2, 7)))]
    return {"zone": zone.key, "first": first.isoformat(), "now": now.isoformat(), "crm": crm, "accounts": accounts,
            "contacts": contacts, "deals": deals, "sends": sends, "log": list(log.values()),
            "again": sorted(again), "reported": reported, "marks": marks,
            "runs": runs, "writes": list(writes.values()), "merges": list(merges.values()) if r.random() < 0.7 else None,
            "listed": list(listed.values()) if r.random() < 0.8 else None, "connected": r.random() < 0.85,
            "read": (now - timedelta(days=r.choice((0, 0, 0, 1, 6, 7, 8, 40)))).isoformat(),
            "copy": r.random() < 0.93, "tests": tests if r.random() < 0.8 else None}  # fmt: skip


def _test(r: random.Random, n: int, ended: date) -> Case:
    outcome = r.choice(("win", "win", "loss", "inconclusive"))
    status = r.choice(("concluded", "concluded", "concluded", "running", "abandoned", "planned"))
    arms = [{"id": "A", "role": "control", "description": r.choice((None, "Short <b>note</b>", "y" * 200))},
            {"id": "B", "role": "treatment", "description": "Question"}]  # fmt: skip
    r.shuffle(arms)
    counts = {k: {"delivered": r.randint(500, 5000), "positive_replies": r.randint(0, 90),
                  "guardrails_ok": r.random() < 0.85} for k in "AB"}
    results = {"outcome": outcome, "confidence": r.choice(("high", "medium", "low", "insufficient")), "per_arm": counts,
               "guardrails_ok": r.random() < 0.85, "lift": {"arm": "B"}}  # fmt: skip
    return {"id": f"dec-{n}", "status": status, "ended": ended.isoformat() if status == "concluded" else None,
            "channel": "email", "results": results if status == "concluded" else None,
            "provenance": r.choice(("api", "manual")), "verified_by": r.choice((None, "@alex")),
            "prereg": {"arms": arms, "primary_metric": "positive_reply_rate"}}  # fmt: skip


# --- the second reading ----------------------------------------------------------------------------------------------


def expected(c: Case) -> dict[str, Any]:
    """The numbers the page must show: each a count, "?" for not measured, or "n+" for at least n."""
    zone, first = ZoneInfo(c["zone"]), date.fromisoformat(c["first"])
    last = (first.replace(year=first.year + first.month // 12, month=first.month % 12 + 1)) - timedelta(days=1)
    now = datetime.fromisoformat(c["now"])

    def day(text: str) -> date:
        return datetime.fromisoformat(text).astimezone(zone).date()

    def crm_day(text: str | None) -> date | None:
        if not text or text in BROKEN:
            return None
        if text[11:19] == "00:00:00":
            return date.fromisoformat(text[:10])
        return day(text)

    def inside(d: date | None) -> bool:
        return d is not None and first <= d <= last

    def show(n: int, sure: bool) -> str:
        return str(n) if sure else f"{n}+" if n else "?"

    reach: dict[str, list[tuple[date, str]]] = {h: [] for h in HASHES}
    for t, message, where, at, who, status in c["sends"]:
        if t == "acme" and status == "sent" and not message.startswith("email-test."):
            reach[who].append((day(at), where))
    answers = []
    for t, who, channel, event, at in c["log"]:
        if t != "acme":
            continue
        answers.append((who, event, day(at)))
        if (channel, event) in (("linkedin", "sent"), ("phone", "no_answer"), ("phone", "replied")):
            reach[who].append((day(at), channel))
    answers += [(who, event, day(at)) for t, who, _, event, at in c["again"] if t == "acme"]
    answers += [(who, "stop", day(at)) for t, who, kind, at in c["reported"]
                if t == "acme" and kind in ("unsubscribe", "complaint")]  # fmt: skip
    anyone = any(reach.values())
    over = now.astimezone(zone).date() > last
    midnight = _at(last + timedelta(days=1), zone, 0)
    need = midnight if over else now - timedelta(days=7)
    used = {w for rows in reach.values() for d, w in rows if first - timedelta(days=90) <= d <= last and w != "phone"}
    heard = all(any(t == "acme" and w == where and datetime.fromisoformat(at) >= need for t, w, at in c["marks"])
                for where in used)  # fmt: skip

    for t, message, _, _, who, status in c["sends"]:  # a yes to an email that may never have been sent
        if (t, status) == ("acme", "drafted") and not message.startswith("email-test.") and not reach[who]:
            heard &= not any(w == who and e in ("interested", "meeting") and first - timedelta(days=90) <= d <= last
                             for w, e, d in answers)  # fmt: skip

    def after_us(who: str, d: date) -> bool:
        return any(seen <= d for seen, _ in reach[who])

    met = {w for w, e, d in answers if e == "meeting" and inside(d)}
    met = {w for w in met if after_us(w, max(d for x, e, d in answers if (x, e) == (w, "meeting") and inside(d)))}
    out: dict[str, Any] = {"meetings": show(len(met), heard) if anyone else "?"}

    into = {a["account_id"]: a["merged_into"] for a in c["accounts"]}

    def home(key: str) -> str:
        path = [key]
        while into.get(path[-1]) in into and into[path[-1]] not in path:
            path.append(into[path[-1]])
        return path[-1]

    homes = {h: {home(x["account_id"]) for x in c["contacts"] if x["email_hash"] == h and x["account_id"] in into}
             for h in HASHES}  # fmt: skip
    yes = [(next(iter(homes[w])), d, [n for x, e, n in answers if x == w and e in ("stop", "not_interested") and n >= d])
           for w, e, d in answers if e in ("interested", "meeting") and len(homes[w]) == 1 and after_us(w, d)]  # fmt: skip
    new, won, back, loose, blind = set(), set(), set(), False, False
    for x in c["deals"]:
        made, closed = crm_day(x["created_at"]), crm_day(x["closed_at"])
        for firm, d, noes in yes:
            if firm != home(x["account_id"]) or made is None or not 1 <= (made - d).days <= 90 or any(
                    n <= made for n in noes):  # fmt: skip
                continue
            busy = False
            for y in c["deals"]:
                y_made, y_closed = crm_day(y["created_at"]), crm_day(y["closed_at"])
                gone = y["outcome"] == "lost" and y_closed is not None and y_closed < d
                busy |= y is not x and home(y["account_id"]) == firm and (y_made is None or y_made <= d) and not gone
                before = made - timedelta(days=1)  # whatever stood the day before this one was opened
                gone = y["outcome"] == "lost" and y_closed is not None and y_closed < before
                busy |= y is not x and home(y["account_id"]) == firm and (y_made is None or y_made <= before) and not gone
            if not busy:
                new |= {x["opp_id"]} if inside(made) else set()
                won |= {x["opp_id"]} if x["outcome"] == "won" and inside(closed) else set()
                loose |= x["outcome"] == "won" and closed is None
    for x in c["deals"]:
        closed = crm_day(x["closed_at"])
        rows = [(day(at), stage, outcome) for t, crm, key, kind, at, stage, outcome in c["listed"] or ()
                if (t, crm, key) == ("acme", c["crm"], x["opp_id"]) and kind != "new_lead"]  # fmt: skip
        tied, moved, masked = False, False, False
        for firm, d, noes in yes:
            for seen, stage, outcome in rows if firm == home(x["account_id"]) else ():
                if not inside(d) or not 1 <= (d - seen).days <= 90:
                    continue
                until = closed if x["outcome"] == "won" and closed else date.max
                if until <= d or any(n <= until for n in noes):
                    continue
                tied = True
                moved |= outcome != x["outcome"] or stage not in (x["stage"], "see the record")
                masked |= stage == "see the record"
        if x["opp_id"] in new | won:
            continue
        if tied and moved and x["outcome"] != "lost":
            back.add(x["opp_id"])
        blind |= tied and masked and not moved and x["outcome"] != "lost"
    read = datetime.fromisoformat(c["read"])
    fresh = heard and read >= min(midnight, now - timedelta(days=7))
    counted = anyone and c["copy"]
    out |= {"new": show(len(new), fresh) if counted else "?", "won": show(len(won), fresh and not loose) if counted else "?"}
    can = counted and c["crm"] != "csv" and any(
        row[:2] == ("acme", c["crm"]) and row[3] != "new_lead" for row in c["listed"] or ())  # fmt: skip
    out["revived"] = show(len(back), fresh and not blind) if can else "?"
    amounts = [(x.get("currency") or "USD", x["amount"] or 0) for x in c["deals"] if x["opp_id"] in new and counted]
    out["new_money"] = [sum(a for code, a in amounts if code == each and a > 0) for each in ("USD", "CAD")]

    mine = {run: before for t, run, crm, before, status in c["runs"]
            if (t, crm) == ("acme", c["crm"]) and status != "previewed"}  # fmt: skip
    cells: dict[tuple[str, ...], list[tuple[datetime, int, Any]]] = {}
    for w in c["writes"] if c["connected"] else ():
        if w[0] == "acme" and w[1] in mine and w[7] in ("written", "sending") and w[5] in ("phone", "city", *(
                {"hubspot": ["OwnerId"], "salesforce": ["hubspot_owner_id"]}.get(c["crm"], []))):  # fmt: skip
            chain = [w[1]]
            while mine[chain[-1]] in mine:
                chain.append(mine[chain[-1]])
            cells.setdefault((chain[-1], *w[3:6]), []).append((datetime.fromisoformat(w[8]), len(chain) - 1, w))
    records, unsure = set(), False
    for cell in cells.values():
        end = max(cell, key=lambda x: x[:2])
        done = [x for x in cell if x[1] in (0, 2, 4, 6)]
        if done and inside(day((best := max(done, key=lambda x: x[:2]))[2][8])):
            unsure |= end[2][7] == "sending"
            records |= {best[2][3:5]} if end is best and end[2][7] == "written" else set()
    joined = [m for m in c["merges"] or () if (m[0], m[2]) == ("acme", c["crm"]) and inside(day(m[7]))]
    records |= {("accounts", m[5]) for m in joined if m[6] == "merged"}
    unsure |= any(m[6] in ("sending", "merged_check") for m in joined)
    out["fixed"] = show(len(records), c["connected"] and not unsure) if mine and c["crm"] != "csv" else "?"
    ended = [t for t in c["tests"] or () if t["status"] == "concluded" and inside(date.fromisoformat(t["ended"]))]
    out["winners"] = "?" if c["tests"] is None else str(sum(
        t["results"]["guardrails_ok"] and t["results"]["confidence"] in ("high", "medium")
        and t["results"]["outcome"] in ("win", "loss")
        and t["results"]["per_arm"][{"win": "B", "loss": "A"}[t["results"]["outcome"]]]["guardrails_ok"]
        for t in ended))  # fmt: skip
    return out


# --- one run ---------------------------------------------------------------------------------------------------------


def _shown(f: monthly.Figure) -> str:
    return str(f).replace("Not measured", "?").replace(",", "") if not str(f).startswith("At least ") else (
        str(f).removeprefix("At least ") + "+")  # fmt: skip


def _total(said: str, sign: str) -> int:
    """An amount read back off the page's own words."""
    found = re.search(sign + r"([\d,]+)", said)
    return int(found[1].replace(",", "")) if found else 0


def load(w: World, c: Case) -> None:
    db = w.conn
    for t in TABLES:
        db.execute(f"DELETE FROM {t}" if t not in ("crm_merges", "revenue_listed") else f"DROP TABLE IF EXISTS {t}")
    db.executemany("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                   "(?, ?, ?, ?, 'live', ?, ?)", c["sends"])  # fmt: skip
    db.executemany("INSERT INTO outreach_log (tenant, to_sha256, channel, event, day, at, logged_at) VALUES "
                   "(?, ?, ?, ?, ?, ?, 'x')", [(*r[:4], r[4] if r[3] == "no_answer" else "", r[4]) for r in c["log"]])
    db.executemany("INSERT INTO outreach_answers (tenant, to_sha256, channel, event, at) VALUES (?, ?, ?, ?, ?)",
                   c["again"])  # fmt: skip
    db.executemany("INSERT INTO email_events (event_id, tenant, to_sha256, kind, at, provider) VALUES (?, ?, ?, ?, ?, "
                   "'gmail')", [(str(n), *e) for n, e in enumerate(c["reported"])])  # fmt: skip
    db.executemany("INSERT INTO integration_events (event_id, tenant, provider, at, event) VALUES (?, ?, ?, ?, 'replies "
                   "checked')", [(str(n), *m) for n, m in enumerate(c["marks"])])  # fmt: skip
    db.executemany("INSERT INTO crm_write_runs (tenant, run_id, crm, undo_of, kind, status, account, made_at, "
                   "settings_sha256) VALUES (?, ?, ?, ?, ?, ?, 'x', 'x', 'x')",
                   [(*r[:4], "undo" if r[3] else "write", r[4]) for r in c["runs"]])  # fmt: skip
    db.executemany("INSERT INTO crm_writes (tenant, run_id, crm, object, record_id, field, before, status, at) VALUES "
                   "(?, ?, ?, ?, ?, ?, ?, ?, ?)", c["writes"])  # fmt: skip
    if c["merges"] is not None:
        db.execute(MERGES)
        db.executemany("INSERT INTO crm_merges (tenant, run_id, crm, position, keep_id, merge_id, status, at) VALUES "
                       "(?, ?, ?, ?, ?, ?, ?, ?)", c["merges"])  # fmt: skip
    if c["listed"] is not None:
        db.execute(LISTED)
        db.executemany("INSERT INTO revenue_listed (tenant, crm, record_id, account_id, kind, listed_at, stage, "
                       "outcome) VALUES (?, ?, ?, 'x', ?, ?, ?, ?)", c["listed"])  # fmt: skip
    w.crm = c["crm"]
    if c["connected"]:
        w.writeback()


def problems(w: World, c: Case) -> list[str]:
    """What is wrong with this month's page, if anything."""
    load(w, c)
    month, now = monthly.Month(date.fromisoformat(c["first"])), datetime.fromisoformat(c["now"])
    tables = {"accounts": c["accounts"], "contacts": c["contacts"], "opportunities": c["deals"]}
    r = monthly.build(w.conn, "acme", c["crm"], month, now, decisions="none" if c["tests"] is None else c["tests"],
                      copy=(tables, datetime.fromisoformat(c["read"])) if c["copy"] else "none")  # fmt: skip
    got = {"meetings": _shown(r.meetings), "new": _shown(r.new_deals), "won": _shown(r.won), "fixed": _shown(r.fixed),
           "revived": _shown(r.revived), "winners": _shown(r.winners),
           "new_money": [_total(monthly.money(r.deals), sign) for sign in (r"\$", "CAD ")]}  # fmt: skip
    want = expected(c)
    out = [f"{k}: page says {got[k]}, should be {want[k]}" for k in want if got[k] != want[k]]
    page = monthly.to_html(r, "Acme <b>")
    body = page.split("</style>")[1]
    out += [f"raw {bad} on the page" for bad in ("<script", "<b>note", "Acme <b>") if bad in body]
    out += ["tags don't match" for t in ("ul", "li", "div", "p") if body.count(f"<{t}>") + body.count(f"<{t} ")
            != body.count(f"</{t}>")]  # fmt: skip
    out += ["a line too long for the page" for line in html.unescape(body).split("<li>")[1:]
            if len(line.split("</li>")[0]) > 600]  # fmt: skip
    out += ["too many rows for one page" for part in body.split("<ul>")[1:] if part.split("</ul>")[0].count("<li>") > 6]
    return out


def part(work: tuple[int, int]) -> tuple[int, set[bytes], Counter[str], list[tuple[int, list[str]]]]:
    """Runs seeds [start, stop): how many, which months they were, how often each number was real, and failures."""
    w, seen, met, bad = World(), set[bytes](), Counter[str](), list[tuple[int, list[str]]]()
    w.conn.execute("PRAGMA foreign_keys = OFF")
    was, zone = os.environ.get("TZ"), ""
    try:
        for seed in range(*work):
            c = make(seed)
            if c["zone"] != zone:
                zone = os.environ["TZ"] = c["zone"]
                time.tzset()
            seen.add(hashlib.blake2b(json.dumps(c).encode(), digest_size=10).digest())
            try:
                found = problems(w, c)
            except Exception as err:
                found = [f"crashed: {type(err).__name__}: {err}"]
            if found:
                bad.append((seed, found))
            met.update(f"{k} {'not measured' if v == '?' else 'zero' if v in ([0, 0], '0') else 'counted'}"
                       for k, v in expected(c).items())  # fmt: skip
    finally:
        os.environ.pop("TZ") if was is None else os.environ.update(TZ=was)
        time.tzset()
    return work[1] - work[0], seen, met, bad


def main(argv: Sequence[str]) -> int:
    total, start = int(argv[0]), int(argv[1]) if len(argv) > 1 else 0
    parts = [(s, min(s + 10_000, start + total)) for s in range(start, start + total, 10_000)]
    runs, seen, met, bad, began = 0, set[bytes](), Counter[str](), list[tuple[int, list[str]]](), time.monotonic()
    with multiprocessing.Pool(4) as pool:
        for n, distinct, reached, failed in pool.imap_unordered(part, parts):
            runs, seen, met, bad = runs + n, seen | distinct, met + reached, bad + failed
            print(f"{runs:,} runs, {len(bad):,} failed, {time.monotonic() - began:.0f} s", flush=True)
    kinds = Counter(line.split(":")[0] for _, lines in bad for line in lines)
    print(f"TOTAL {runs:,} runs, {len(seen):,} different months, {len(bad):,} failed {dict(kinds)}")
    print("reached:", json.dumps(dict(sorted(met.items()))))
    for seed, lines in sorted(bad)[:20]:
        print(f"  seed {seed}: {'; '.join(lines)}")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
