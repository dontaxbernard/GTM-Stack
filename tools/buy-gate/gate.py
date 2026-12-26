#!/usr/bin/env python3
"""The buy gate: no lead's email or phone is paid for until the research is done, the council said buy, and Donta
pressed yes. Python 3.9+, nothing to install.

    gate.py check BATCH           judge a batch folder. Buys nothing.
    gate.py run BATCH DIGEST      buy a batch that passed. Claude Code shows Donta the companies and the most it can
                                  cost, and nothing is bought unless Donta allows it.
    gate.py free LIST.csv         look up and check emails, any tier, with the seller's 30 free of each a day
    gate.py emails LIST.csv       pay for the emails still missing. Claude Code shows Donta the most it can cost.
    gate.py phones LIST.csv       pay for the phones on a list Donta opened. Shows the most it can cost, like emails.
    gate.py log                   what was bought through the gate
    gate.py status                is the gate on, and is every part of it in place
    gate.py install | uninstall   switch it on or off for Claude Code on this computer
    gate.py hook                  what Claude Code runs before each tool (reads JSON, answers JSON)

README.md says what goes in a batch folder, what passes and what the gate can't stop.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import html
import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404
import sys
import time
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

Row = dict[str, str]
Numbered = Sequence[tuple[int, Row]]
Found = list[tuple[str, str]]  # what is wrong: HOLD or FAIL, and why. Both block a purchase
Opener = Callable[[str], Optional[str]]
Say = Callable[[str], None]
Buyer = Callable[[str, Row], tuple[Optional[str], Optional[float]]]
Answer = Optional[tuple[str, str]]  # ("deny" or "ask", why), or None to let Claude Code carry on as usual

HOME = Path(os.environ.get("BUY_GATE_HOME") or Path.home())  # tests point it at a made-up home folder
BASE = HOME / ".hilkane" / "buy-gate"
SELF, REAL, PASSED = BASE / "gate.py", BASE / "treg-real", BASE / "passed.json"
LEDGER, SEEN = BASE / "ledger.jsonl", BASE / "seen.json"
UNREAD = BASE / "unread.jsonl"  # what the seller sent back when it wasn't an answer; stays on this computer
TREG, SETTINGS = HOME / ".local" / "bin" / "treg", HOME / ".claude" / "settings.json"

# ---- The settings: the Tier 1 rule Donta picked on December 25, 2026. Only Donta changes one. ----
SALES = (5.0, 50.0)  # yearly sales, $ millions
CLEAR = (5.0, 40.0)  # an exact figure in here can turn a range that crosses a limit into a second vote
STAFF, STAFF_LIMIT = (20.0, 200.0), 250.0
REPS = (5.0, 30.0)  # named salespeople
STATES = re.compile("(A[KLRZ]|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ADEINOST]|N[CDEHJMVY]|O[HKR]|PA|RI|S[CD]|T[NX]|"
                    "UT|V[AT]|W[AIVY])", re.IGNORECASE)  # the whole country
CRMS = {"hubspot", "salesforce", "pipedrive", "zoho", "freshsales", "close", "copper", "keap", "monday", "insightly",
        "nutshell", "crm in its own words"}  # the last: its own page says the reps keep a CRM, without naming it
OWNERS = {"family owned", "founder owned", "private owners", "employee owned"}  # "founder" alone doesn't say who owns
OUTSIDERS = {"investment firm", "venture firm", "another company"}  # any stake at all
SOURCES = {"zoominfo": "zoominfo.com", "leadiq": "leadiq.com", "clay": "clay.com", "prospeo": "prospeo.io",
           "growjo": "growjo.com", "contactout": "contactout.com"}  # fmt: skip
SIGNS = {  # what happened: its kind, and whether it is strong. Two different kinds are needed, one of them strong
    "bought a company": ("growth by buying", True), "new owner": ("new leader", True),
    "new sales leader from outside": ("new leader", True), "sales rep left": ("reps leaving", True),
    "switched system": ("new system", True), "new branch": ("new branch", False)}  # fmt: skip
KINDS = 2
LEFT = 2  # different salespeople who must have left before "sales rep left" counts
RECENT = 365  # days an event counts for
FIGURE = 548  # days a size figure counts for: 18 months
FRESH = 7  # days since a page was looked at
PEOPLE = 2  # confirmed people per company
HELD = 30  # days a hold may stand before it fails
ENOUGH_TRIED = 20  # companies researched with none passing: stop and look at the evidence rules
BUILDERS = ("job titles", "staff list", "careers page")  # each looked at for in-house developers and operations people
ADVANCED = {"clay": "it already uses Clay", "certifications": "it shows an enterprise security certification"}
MAX = {"email": 0.06, "phone": 0.20}  # the most one lookup may cost, in dollars; passed to the seller as its cap
BATCH_MAX = 5.00
PASS_HOURS = 24
ASK_MINUTES = 30
# While this says anything, no batch can be bought, whatever it scores. Empty it once Donta has seen the test results.
LOCKED = "Buying is locked until Donta has seen the gate's test results and says to unlock it."
# Batches Donta opened by name, by research digest: a changed file closes them again. In these only, a sign whose page
# the gate can't confirm may rest on that page plus Clay agreeing (the card Donta answered on December 25, 2026).
ONCE = {"402be05a2c9647fb"}
# Batches where a lookup before this time had no readable answer, and the Treg balance showed no charge or hold for it.
UNCHARGED = {"402be05a2c9647fb": "2026-12-25T19:20"}
VALID = "valid, on the company's domain"
FREE_DAILY = 30  # the seller's free email lookups a day, and its free email checks
# Lists whose phones Donta asked for without the research, by the file's fingerprint: a changed list is closed again.
PHONE_LISTS = {
    "f350bd79b44352c1",  # 11 people, December 26, 2026: $2.20 at most
    "f079ed437c011efb",  # 2 people at one company, December 26, 2026: $0.40 at most
    "34d9db4e7a9fffd2",  # 7 people, December 26, 2026: $1.40 at most
}
LEADER = re.compile(r"\b(owner|co-?owner|founder|co-?founder|president|ceo|chief executive officer|managing partner)\b")
SALES_HEAD = re.compile(r"\b(vice president( global)? sales|(sales|revenue) director|director sales|head sales|"
                        r"chief (revenue|sales|commercial) officer)\b")  # as words() writes a title: no "of" or "and"
PART = re.compile(r"\b(assistant|associate|regional|area|district|territory|inside|former|to)\b")  # not the whole team
NOT_LEADER = re.compile(r"\bvice president\b|\bassistant to (president|ceo|owner)\b")
GONE = re.compile(r"\b(former|formerly|ex|previous|previously|past|retired|until)\b")
SHORT = {"vp": "vice president", "svp": "senior vice president", "ceo": "chief executive officer", "gm":
         "general manager", "cro": "chief revenue officer", "coo": "chief operating officer", "dir": "director",
         "mgr": "manager"}  # fmt: skip
FILES = {
    "companies.csv": ("Account", "Website"),
    "evidence.csv": ("Website", "Check", "Contact Name", "Value", "Quote", "Source",
                     "Source URL", "Checked On", "Happened On", "Cause", "Why It Matters"),
    "leads.csv": ("Account", "Website", "Contact Name", "Contact Title", "Contact LinkedIn URL", "Work Email",
                  "Phone"),
    "proof.csv": ("Account", "Contact Name", "Source", "Source URL", "Checked On", "Name Seen",
                  "Company Website Seen", "Title Seen", "Still There"),
}  # fmt: skip
CHECKS = {"owner", "deal search", "sales", "staff", "sales team", "reorders", "head office", "crm", "signal", *BUILDERS,
          *ADVANCED}
QUOTED = ("owner", "reorders", "signal")  # the gate opens these pages itself and looks for the quoted words
COUNCIL = ("responses-named.md", "reviews.md", "verdict.md")
HOLD, FAIL, PASS = "HOLD", "FAIL", "PASS"


class Refused(Exception):
    """Said to the person as it is. Nothing was bought when this is raised before a run starts."""


class TurnedDown(Refused):
    """The seller refused a lookup and charged nothing, so it can be asked for again."""


# ---- reading a batch ----
def site(text: str) -> str:
    text = text.strip().lower()
    host = urlsplit(text if "//" in text else "//" + text).hostname or ""
    return host[4:] if host.startswith("www.") else host


def host_key(text: str) -> str:
    """The part that says whose site it is, so app.example.com and example.com are one source."""
    parts = site(text).split(".")
    return ".".join(parts[-3:] if len(parts) > 2 and len(parts[-2]) <= 3 and len(parts[-1]) == 2 else parts[-2:])


def day(text: str) -> date | None:
    try:
        return datetime.strptime(text.strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def words(text: str) -> str:
    plain = re.sub(r"[^\w\s]", " ", text.casefold().replace("’", "").replace("'", ""))
    return " ".join(SHORT.get(w, w) for w in plain.split() if w not in ("of", "and", "the"))


def profile(url: str) -> str:
    if host_key(url) != "linkedin.com":
        return ""
    found = re.match(r"/in/([^/?#]+)/?\Z", urlsplit(url.strip() if "//" in url else "//" + url.strip()).path)
    return found.group(1).casefold() if found else ""


def load(batch: Path) -> tuple[dict[str, list[Row]], str]:
    out: dict[str, list[Row]] = {}
    digest = hashlib.sha256()
    for name, columns in FILES.items():
        try:
            raw = (batch / name).read_bytes()
            rows = list(csv.DictReader(raw.decode("utf-8-sig").splitlines(), strict=True))
        except (OSError, UnicodeDecodeError, csv.Error):
            raise Refused(f"{name} is missing from the batch folder or can't be read") from None
        if not rows:
            raise Refused(f"{name} has no rows")
        if missing := [c for c in columns if c not in rows[0]]:
            raise Refused(f"{name} is missing column(s): {', '.join(missing)}")
        if any(None in r or None in r.values() for r in rows):
            raise Refused(f"{name} has a row with too many or too few cells, so its values may be in the wrong columns")
        out[name] = [{c: r[c].strip() for c in columns} for r in rows]
        digest.update(name.encode() + b"\0" + hashlib.sha256(raw).digest())
    return out, digest.hexdigest()[:16]


def council(batch: Path, digest: str) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """The council's ruling per website, and what is wrong with the ruling itself."""
    try:
        said = json.loads((batch / "council.json").read_text(encoding="utf-8"))
        rulings = {site(k): v for k, v in said["companies"].items()}
        done = (said["finished"] is True and said["chairman"] is True and said["advisors"] >= 5
                and said["reviews"] >= 5)  # fmt: skip
        about = said["digest"]
        if not all(isinstance(v, dict) and isinstance(v.get("holds"), list) for v in rulings.values()):
            raise TypeError
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}, ["no council verdict yet (council.json is missing or can't be read)"]
    wrong = []
    if not done:
        wrong.append("the council hasn't finished: 5 advisors, 5 reviews and the chairman are all needed")
    if about != digest:
        wrong.append("the research changed after the council ruled, so the council must rule again")
    for name in COUNCIL:
        if not (batch / "council" / name).is_file() or (batch / "council" / name).stat().st_size < 200:
            wrong.append(f"council/{name} is missing or empty")
    return rulings, wrong


# ---- judging ----
def fresh(row: Row, today: date, where: str) -> str:
    seen = day(row["Checked On"])
    if seen is None or seen > today:
        return f"{where}: Checked On isn't a past day like 2026-12-25"
    if (today - seen).days > FRESH:
        return f"{where}: last looked at {seen}, over {FRESH} days ago"
    return ""


def span(text: str) -> tuple[float, float] | None:
    """`40.3` or `10-25` as a low and a high; None when it isn't a number."""
    found = re.fullmatch(r"(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?", text.strip())
    if not found:
        return None
    low, high = float(found.group(1)), float(found.group(2) or found.group(1))
    return (low, high) if low <= high else None


def inside(got: tuple[float, float], limits: tuple[float, float]) -> bool:
    return limits[0] <= got[0] and got[1] <= limits[1]


def outside(got: tuple[float, float], limits: tuple[float, float]) -> bool:
    return got[1] < limits[0] or got[0] > limits[1]


def size_source(r: Row, home: str) -> str | None:
    """Who gives this size: "company", "press" or one of SOURCES. None when its page isn't theirs."""
    name, host = r["Source"].casefold(), host_key(r["Source URL"])
    if name == "company":
        return name if host == host_key(home) else None
    if name == "press":
        return name if host and host != host_key(home) and host not in SOURCES.values() else None
    return name if name in SOURCES and host in (SOURCES[name], *([""] if name == "clay" else [])) else None


def votes(rows: Sequence[Row], home: str, today: date, name: str) -> tuple[dict[str, tuple[float, float]], Found]:
    """One size per source. A source that contradicts itself, or a figure too old or unreadable, is a hold."""
    out: dict[str, tuple[float, float]] = {}
    wrong: Found = []
    for r in rows:
        who, got = size_source(r, home), span(r["Value"])
        dated = day(r["Happened On"]) or (day(r["Checked On"]) if who in SOURCES else None)
        if who is None or got is None:
            wrong.append((HOLD, f"{name}: '{r['Value']}' from '{r['Source']}' isn't a size from a source we accept"))
        elif dated is None or not 0 <= (today - dated).days <= FIGURE:
            wrong.append((HOLD, f"{name}: the figure from {who} has no date in the last 18 months"))
        elif out.setdefault(who, got) != got:
            wrong.append((HOLD, f"{name}: {who} gives two different figures"))
    return out, wrong


def size(rows: Sequence[Row], home: str, today: date) -> Found:
    got, wrong = votes(rows, home, today, "sales")
    if wrong:
        return wrong
    if named := {k: v for k, v in got.items() if k in ("company", "press")}:
        if all(inside(v, SALES) for v in named.values()):
            return []
        if all(outside(v, SALES) for v in named.values()):
            who = " and ".join(sorted(named))
            return [(FAIL, f"sales are outside ${SALES[0]:g}M-${SALES[1]:g}M by the {who} figure")]
        return [(HOLD, "sales: the named figures don't settle it")]
    figures = [v for n, v in enumerate(got.values()) if v[0] < v[1] or v not in list(got.values())[:n]]  # copies: once
    yes = [v for v in figures if inside(v, SALES)]
    no = [v for v in figures if outside(v, SALES)]
    crossing = [v for v in figures if v not in yes and v not in no]
    # One exact, clear figure within a range that crosses a limit: the range counts as the second vote.
    paired = any(v[0] == v[1] and inside(v, CLEAR) and any(inside(v, c) for c in crossing) for v in yes)
    if (not no and (len(yes) >= 2 or paired)) or (len(no) == 1 and len(yes) >= 3):
        return []
    verdict = FAIL if len(no) >= 3 or (len(no) == 2 and not yes) else HOLD
    return [(verdict, f"sales not proven: {len(yes)} different figure(s) inside ${SALES[0]:g}M-${SALES[1]:g}M, "
                      f"{len(no)} outside")]  # fmt: skip


def headcount(rows: Sequence[Row], home: str, today: date) -> Found:
    got, wrong = votes(rows, home, today, "staff")
    if wrong:
        return wrong
    yes = [v for v in got.values() if inside(v, STAFF)]
    no = [v for v in got.values() if outside(v, STAFF)]
    if len(yes) >= 2 and not any(v[1] > STAFF_LIMIT for v in got.values()):
        return []
    return [(FAIL if len(no) >= 2 and not yes else HOLD,
             f"staff not proven: {len(yes)} source(s) inside {STAFF[0]:g}-{STAFF[1]:g}, {len(no)} "
             "outside")]  # fmt: skip


def open_page(url: str) -> str | None:
    """A page's words, or None when it can't be opened."""
    try:
        ask = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(ask, timeout=20) as page:  # nosec B310
            text = page.read(3_000_000).decode("utf-8", "replace")
    except Exception:  # any failure to open means "not confirmed", never "fine"
        return None
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    return words(html.unescape(re.sub(r"<[^>]+>", " ", text)))


def unproven(r: Row, opener: Opener) -> str:
    """Why the page doesn't prove its row, or nothing when it opens now and holds the words copied from it."""
    page = opener(r["Source URL"])
    if page is None:
        return f"I couldn't open its page ({site(r['Source URL'])})"
    return "" if f" {words(r['Quote'])} " in f" {page} " else f"I opened its page and couldn't find \"{r['Quote']}\""


def quoted(r: Row, opener: Opener) -> bool:
    return not unproven(r, opener)


def readable(n: int, r: Row, today: date) -> Found:
    """What stops an evidence row from counting at all."""
    where = f"evidence row {n} ({r['Check']})"
    if r["Check"] not in CHECKS:
        return [(HOLD, f"{where} isn't a check I know")]
    from_clay = r["Source"].casefold() == "clay" and r["Check"] in ("sales", "staff", "signal", *BUILDERS, "clay")
    a_page = r["Source URL"].startswith("https://") and site(r["Source URL"])
    if not a_page and not (from_clay and not r["Source URL"]):
        return [(HOLD, f"{where} has no https page to prove it")]
    if r["Check"] in QUOTED and len(words(r["Quote"]).split()) < 3:
        return [(HOLD, f"{where} needs at least 3 words copied from its page")]
    stale = fresh(r, today, where)
    return [(HOLD, stale)] if stale else []


def judge_company(home: str, evidence: Numbered, leads: Sequence[Row], proof: Numbered, today: date,
                  opener: Opener, once: bool) -> Found:  # fmt: skip
    why: Found = []
    good: dict[str, list[Row]] = {c: [] for c in CHECKS}
    for n, r in evidence:
        if wrong := readable(n, r, today):
            why += wrong
        elif r["Check"] in ("owner", "reorders") and (doubt := unproven(r, opener)):
            why.append((HOLD, f"{r['Check']}: {doubt}"))
        else:
            good[r["Check"]].append(r)
    values = {c: {r["Value"].casefold() for r in rows} for c, rows in good.items()}

    if stake := (values["owner"] | values["deal search"]) & OUTSIDERS:
        why.append((FAIL, f"part of it belongs to an outside owner ({sorted(stake)[0]})"))
    elif not values["owner"] or values["owner"] - OWNERS:
        why.append((HOLD, "no page names a founder, family, private people or employees as its owners"))
    elif values["deal search"] != {"none found"}:
        why.append((HOLD, "no search from the last 7 days shows it hasn't sold a stake"))
    why += size(good["sales"], home, today)
    why += headcount(good["staff"], home, today)
    reps = [span(r["Value"]) for r in good["sales team"]]
    if not reps or any(g is None or g[0] != g[1] for g in reps):
        why.append((HOLD, "its salespeople haven't been counted by name"))
    elif any(g and not inside(g, REPS) for g in reps):
        why.append((FAIL, f"its sales team isn't {REPS[0]:g} to {REPS[1]:g} people"))
    if "one-time" in values["reorders"]:
        why.append((FAIL, "it only makes one-time sales"))
    elif not any(r["Value"].casefold() in ("yes", "big deals") and host_key(r["Source URL"]) == host_key(home)
                 for r in good["reorders"]):  # fmt: skip
        why.append((HOLD, "no page of its own shows big deals, or things businesses buy again and again"))
    builders = set().union(*(values[c] for c in BUILDERS))
    if builders - {"none found", "one developer", "client programmers only"}:
        why.append((FAIL, "it has its own developers or operations people"))
    elif "one developer" in builders:
        why.append((HOLD, "it has one developer of its own"))
    elif missing := [c for c in BUILDERS if not values[c]]:
        why.append((HOLD, f"in-house builders: {' and '.join(missing)} not checked"))
    for check_name, meaning in ADVANCED.items():
        if values[check_name] - {"none found"}:
            why.append((FAIL, f"too advanced: {meaning}"))
        elif not values[check_name]:
            why.append((HOLD, f"too advanced or not: {check_name} not checked"))
    if "none" in values["crm"]:
        why.append((FAIL, "it has no CRM"))
    elif not any(host_key(r["Source URL"]) != SOURCES["clay"] and r["Value"].casefold() in CRMS
                 and ("own words" not in r["Value"].casefold() or quoted(r, opener)) for r in good["crm"]):  # fmt: skip
        why.append((HOLD, "no page outside Clay shows which CRM it uses"))
    if not values["head office"]:
        why.append((HOLD, "head office not confirmed"))
    elif any(not STATES.fullmatch(v) for v in values["head office"]):
        why.append((FAIL, "its head office is outside the United States"))

    if len({profile(x["Contact LinkedIn URL"]) for x in leads} - {""}) < PEOPLE:
        why.append((HOLD, f"needs {PEOPLE} different people, each with their own LinkedIn link"))
    if not any(leads_it(x) for x in leads):
        why.append((HOLD, "nobody on it is the owner, president or CEO"))
    for x in leads:
        why += judge_person(x, home, [(n, p) for n, p in proof if words(p["Contact Name"]) == words(x["Contact Name"])],
                            today)  # fmt: skip
    return why + judge_signals(good["signal"], leads, today, opener, once)


def counts(r: Row, today: date) -> bool:
    """Is this row a sign on the list, with its cause and a date in the last 12 months?"""
    happened = day(r["Happened On"])
    recent = happened is not None and 0 <= (today - happened).days < RECENT
    return r["Value"].casefold() in SIGNS and recent and bool(words(r["Cause"]))


def judge_signals(rows: Sequence[Row], leads: Sequence[Row], today: date, opener: Opener, once: bool = False) -> Found:
    why: Found = []
    proven: dict[str, bool] = {}  # each sign that counts, and whether its own pages show it (not only Clay)
    told: dict[str, str] = {}  # which kind of sign each quote was used for
    left: dict[str, bool] = {}  # each salesperson who left, and whether a page shows it
    agreed = {(r["Value"].casefold(), words(r["Cause"])) for r in rows if once and r["Source"].casefold() == "clay"}
    for r in rows:
        sign, quote, clay = r["Value"].casefold(), words(r["Quote"]), host_key(r["Source URL"]) in ("", SOURCES["clay"])
        if not counts(r, today) or (clay and sign != "sales rep left"):
            continue  # only departures may rest on Clay's staff records
        if not clay and (sign, words(r["Cause"])) not in agreed and (wrong := unproven(r, opener)):
            why.append((HOLD, f"signal '{r['Value']}': {wrong}"))
        elif told.setdefault(quote, SIGNS[sign][0]) != SIGNS[sign][0]:
            why.append((HOLD, f"signal '{r['Value']}': the same words are used to prove another sign"))
        elif sign == "sales rep left":
            left[words(r["Cause"])] = left.get(words(r["Cause"]), False) or not clay
        else:
            proven[sign] = True
    if len(left) >= LEFT:
        proven["sales rep left"] = sum(left.values()) >= LEFT
    kinds = {SIGNS[sign][0] for sign in proven}
    if not any(SIGNS[sign][1] for sign in proven):
        why.append((FAIL, "no strong buying sign in the last 12 months"))
    elif len(kinds) < KINDS:
        why.append((HOLD, f"only one buying sign ({', '.join(kinds)}), so Tier 2. Tier 1 takes {KINDS}, one strong"))
    elif not any(SIGNS[sign][1] and seen for sign, seen in proven.items()):
        why.append((HOLD, "no strong sign is shown by a page outside Clay"))
    for x in leads:
        mine = [r for r in rows if words(r["Contact Name"]) == words(x["Contact Name"]) and counts(r, today)]
        if not any(len(r["Why It Matters"].split()) >= 6 for r in mine):
            why.append((HOLD, f"{x['Contact Name']}: no signal says why it matters to them and what we'd offer"))
    return why


def judge_person(x: Row, home: str, proof: Numbered, today: date) -> Found:
    who = x["Contact Name"]
    why: Found = []
    sources: set[str] = set()
    if len(words(who).split()) < 2 or len(words(who).split()[-1]) < 2:
        return [(HOLD, f"{who or 'someone'}: no full name")]
    if not x["Contact Title"] or not profile(x["Contact LinkedIn URL"]):
        return [(HOLD, f"{who}: no job title or no LinkedIn link of their own")]
    for n, p in proof:
        where, host = f"{who}, proof row {n}", host_key(p["Source URL"])
        if stale := fresh(p, today, where):
            why.append((HOLD, stale))
        elif p["Still There"].casefold() == "no" or GONE.search(words(p["Title Seen"])):
            why.append((FAIL, f"{where}: says they left"))
        elif p["Still There"].casefold() != "yes":
            why.append((HOLD, f"{where}: doesn't show them still working there"))
        elif words(p["Name Seen"]) != words(who):
            why.append((HOLD, f"{where}: shows another name"))
        elif host_key(p["Company Website Seen"]) != host_key(home):
            why.append((HOLD, f"{where}: doesn't show this company's website"))
        elif words(p["Title Seen"]) != words(x["Contact Title"]):
            why.append((HOLD, f"{where}: shows another job title ({p['Title Seen']})"))
        elif host == "linkedin.com":
            why.append((HOLD, f"{where}: LinkedIn pages are never opened, so one can't be proof"))
        elif p["Source URL"].startswith("https://") and host:
            sources.add(host)
        elif not p["Source URL"] and p["Source"].casefold().startswith("clay"):
            sources.add(SOURCES["clay"])  # a Clay search has no page of its own
        else:
            why.append((HOLD, f"{where}: has no page address"))
    if len(sources) < 2:
        why.append((HOLD, f"{who}: still working there isn't proven by two different sources"))
    return why


def leads_it(lead: Row) -> bool:
    return bool(LEADER.search(NOT_LEADER.sub("", words(lead["Contact Title"]))))


def decides(lead: Row) -> bool:
    """Can this person move a deal forward, by title: an owner, president or CEO, or the head of sales?"""
    title = words(lead["Contact Title"])
    return leads_it(lead) or bool(SALES_HEAD.search(title) and not PART.search(title))


def needs(lead: Row) -> list[str]:
    """What to buy: only for people who can move a deal forward. The others are research, a reason to call."""
    return [i for i, column in (("email", "Work Email"), ("phone", "Phone"))
            if decides(lead) and not lead[column]]


def left(lead: Row, had: set[tuple[str, str]]) -> list[str]:
    return [i for i in needs(lead) if (profile(lead["Contact LinkedIn URL"]), i) not in had]


def most(leads: Sequence[Row], had: set[tuple[str, str]]) -> float:
    return round(sum(MAX[i] for x in leads for i in left(x, had)), 2)


def judge(batch: Path, today: date, opener: Opener = open_page
          ) -> tuple[dict[str, Found], list[str], dict[str, list[Row]], str]:
    """Every company's failures (none means it passed), the batch's own failures, its files and its digest."""
    data, digest = load(batch)
    homes = [site(c["Website"]) for c in data["companies.csv"]]
    whole = []
    if "" in homes or len(set(homes)) < len(homes):
        whole.append("companies.csv has a company with no website, or one listed twice")
    for name in ("evidence.csv", "leads.csv"):
        if stray := {site(r["Website"]) for r in data[name]} - set(homes):
            whole.append(f"{name} has a company that isn't in companies.csv ({sorted(stray)[0] or 'no website'})")
    pages = [profile(x["Contact LinkedIn URL"]) for x in data["leads.csv"]]
    if len(set(pages) - {""}) < len([p for p in pages if p]):
        whole.append("the same person is in leads.csv twice")
    had = looked_up()
    wanted = {(profile(x["Contact LinkedIn URL"]), i) for x in data["leads.csv"] for i in needs(x)}
    # A batch that stopped partway may buy the rest of its own list. Anything else already looked up blocks it.
    if bought := {who for who, i in wanted & had.keys() if had[who, i] != digest or wanted <= had.keys()}:
        whole.append(f"already paid for before: {len(bought)} person(s) ({sorted(bought)[0]}). Use what we have")
    if (cost := most(data["leads.csv"], set(had))) > BATCH_MAX:
        whole.append(f"it could cost ${cost:.2f}; one batch may not pass ${BATCH_MAX:.2f}")
    known = {(c["Account"], words(x["Contact Name"])) for c in data["companies.csv"] for x in data["leads.csv"]
             if site(c["Website"]) == site(x["Website"])}  # fmt: skip
    for n, p in enumerate(data["proof.csv"], 2):  # one that fits nobody may be the one that disagrees
        if (p["Account"], words(p["Contact Name"])) not in known:
            whole.append(f"proof row {n} fits nobody in leads.csv: fix its account or name")
    rulings, wrong = council(batch, digest)
    whole += wrong
    found = {}
    for company, home in zip(data["companies.csv"], homes):
        leads = [x for x in data["leads.csv"] if site(x["Website"]) == home]
        evidence = [(n, r) for n, r in enumerate(data["evidence.csv"], 2) if site(r["Website"]) == home]
        proof = [(n, p) for n, p in enumerate(data["proof.csv"], 2) if p["Account"] == company["Account"]]
        why = judge_company(home, evidence, leads, proof, today, opener, digest in ONCE)
        ruling = rulings.get(home)
        if not wrong and (ruling is None or ruling.get("ruling") != "buy" or ruling["holds"]):
            why.append((HOLD, "the council didn't clear it: " + ("no ruling" if ruling is None else
                        f"ruling '{ruling.get('ruling')}', {len(ruling['holds'])} open hold(s)")))  # fmt: skip
        found[company["Account"]] = why
    return found, whole, data, digest


# ---- buying ----
def ledger() -> list[dict[str, Any]]:
    try:
        return [json.loads(line) for line in LEDGER.read_text(encoding="utf-8").splitlines()]
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise Refused(f"the list of past purchases ({LEDGER}) can't be read, so I can't tell what was already "
                      "bought") from None  # fmt: skip


def looked_up() -> dict[tuple[str, str], str]:
    """Each detail already looked up, with its batch. One the seller refused without charging can be asked for again."""
    had: dict[tuple[str, str], str] = {}
    for e in ledger():
        if e["state"] == "refused" or (e["state"] == "started" and e["at"] < UNCHARGED.get(e["batch"], "")):
            had.pop((e["who"], e["item"]), None)
        else:
            had[e["who"], e["item"]] = e["batch"]
    return had


def note(**entry: object) -> None:
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), **entry}) + "\n")
        f.flush()
        os.fsync(f.fileno())


def save(path: Path, value: object) -> None:
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(value, indent=1), encoding="utf-8")
    os.replace(part, path)


def passed() -> dict[str, Any]:
    try:
        return dict(json.loads(PASSED.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def remember(found: Mapping[str, Found], homes: Mapping[str, str], today: date) -> dict[str, tuple[str, Found]]:
    """Each company's verdict. A hold that has stood for HELD days is a fail."""
    try:
        seen: dict[str, dict[str, str]] = json.loads(SEEN.read_text(encoding="utf-8"))
    except FileNotFoundError:
        seen = {}
    except (OSError, ValueError):
        raise Refused(f"the list of companies already researched ({SEEN}) can't be read") from None
    out = {}
    for name, why in found.items():
        verdict = PASS if not why else FAIL if any(level == FAIL for level, _ in why) else HOLD
        since = seen.get(homes[name], {}).get("held since", "") if verdict != PASS else ""
        if verdict == HOLD and (started := day(since)) and (today - started).days >= HELD:
            verdict, why = FAIL, [*why, (FAIL, f"on hold since {since}, over {HELD} days")]
        seen[homes[name]] = {"verdict": verdict, "held since": since or ("" if verdict == PASS else today.isoformat())}
        out[name] = (verdict, why)
    if SELF.is_file():
        save(SEEN, seen)
    if len(seen) >= ENOUGH_TRIED and not any(v["verdict"] == PASS for v in seen.values()):
        stop = (f"{len(seen)} researched and none passed: stop, and show Donta which checks block them. Look again at "
                "the evidence, not the fit")  # fmt: skip
        out["All companies so far"] = (FAIL, [(FAIL, stop)])
    return out


def check(batch: Path, say: Say = print, opener: Opener | None = None) -> int:
    found, whole, data, digest = judge(batch, date.today(), opener or open_page)
    good = [name for name, why in found.items() if not why]
    homes = {c["Account"]: site(c["Website"]) for c in data["companies.csv"]}
    for name, (verdict, why) in remember(found, homes, date.today()).items():
        say(f"{verdict}  {name}")
        for level, w in why:
            say(f"        - {level}: {w}")
    for w in whole:
        say(f"FAIL  whole batch: {w}")
    say(f"Research digest for the council: {digest}")
    if whole or len(good) < len(found):
        say(f"BLOCKED: {len(good)} of {len(found)} companies pass. Nothing can be bought until every one does. Fix it, "
            "or take the company out of the batch.")  # fmt: skip
        return 1
    had = set(looked_up())
    cost = most(data["leads.csv"], had)
    if not cost:
        say("Nothing to buy: we already hold every email and phone.")
        return 1
    people = [f"{x['Contact Name']} ({x['Account']}): {' and '.join(left(x, had))}"
              for x in data["leads.csv"] if left(x, had)]
    say(f"PASSED: {', '.join(good)}. The most it can cost: ${cost:.2f}.")
    if SELF.is_file():
        save(PASSED, {"digest": digest, "at": time.time(), "companies": good, "people": people,
                      "most": cost, "shown": 0})
        folder = shlex.quote(str(batch.resolve()))
        say(f"Next, on its own line, with a 10-minute limit: python3 {SELF} run {folder} {digest}")
    else:
        say("The gate isn't installed on this computer, so nothing can be bought from here.")
    return 0


def run(batch: Path, digest: str, say: Say = print, buyer: Buyer | None = None) -> int:
    if LOCKED and digest not in ONCE:
        raise Refused(LOCKED)
    record = passed()
    if record.get("digest") != digest or time.time() - record.get("at", 0) > PASS_HOURS * 3600:
        raise Refused("this batch has no pass from the last day: run check first")
    if not 0 <= time.time() - record.get("shown", 0) < ASK_MINUTES * 60:
        raise Refused("Donta wasn't asked about this purchase. Run it directly from Claude Code, on its own line")
    save(PASSED, {})  # one yes, one run
    if buyer is None and (problems := faults()):
        raise Refused(f"part of the gate is out of place ({problems[0]}). Run install again first")
    data, now = load(batch)
    if now != digest:
        raise Refused("the batch's files changed after it passed: run check again")
    had, spent = set(looked_up()), 0.0
    results = kept(batch)
    buyer = buyer or buy
    for home in dict.fromkeys(site(x["Website"]) for x in data["leads.csv"]):
        leads = [x for x in data["leads.csv"] if site(x["Website"]) == home and decides(x)]
        for item in ("email", "phone"):  # every email first: a company with one missing isn't worth its phones
            mailed = [x["Work Email"] or results.get((profile(x["Contact LinkedIn URL"]), "email")) for x in leads]
            if item == "phone" and not all(mailed):
                say(f"{leads[0]['Account']}: an email is missing or not valid, so its phones were not bought")
                continue
            for x in leads:
                who = profile(x["Contact LinkedIn URL"])
                if item not in left(x, had):
                    continue
                if spent + MAX[item] > record["most"] + 1e-9:
                    raise Refused(f"stopped at ${spent:.2f}: the next lookup could pass what Donta approved")
                note(who=who, item=item, state="started", batch=digest, most=MAX[item])
                try:
                    value, cost = buyer(item, x)
                except TurnedDown as no:
                    note(who=who, item=item, state="refused", batch=digest, cost=0)
                    say(f"{x['Contact Name']}, {item}: {no}")
                    continue
                spent += MAX[item] if cost is None else cost
                note(who=who, item=item, state="found" if value else "not found", batch=digest, cost=cost)
                if cost is not None and cost > MAX[item] + 1e-9:
                    raise Refused(f"stopped: one {item} cost ${cost:.2f}, over its ${MAX[item]:.2f} cap")
                results[who, item] = value
                say(f"{x['Contact Name']}, {item}: {'found' if value else 'nothing usable found'}")
                keep(batch, data["leads.csv"], results)
    say(f"Spent ${spent:.2f} of the ${record['most']:.2f} approved.")
    return 0


def kept(batch: Path) -> dict[tuple[str, str], str | None]:
    """What an earlier run of this batch already bought, when it stopped partway."""
    if not (batch / "bought.csv").is_file():
        return {}
    with (batch / "bought.csv").open(encoding="utf-8", newline="") as f:
        return {(profile(x["Contact LinkedIn URL"]), i): x[column] or None for x in csv.DictReader(f)
                for i, column in (("email", "Work Email"), ("phone", "Phone"))}


def keep(batch: Path, leads: Sequence[Row], results: Mapping[tuple[str, str], str | None]) -> None:
    """Written after every lookup, so a stopped run never loses something paid for."""
    part = batch / "bought.csv.part"
    with part.open("w", encoding="utf-8", newline="") as f:
        out = csv.DictWriter(f, FILES["leads.csv"])
        out.writeheader()
        for x in leads:
            who = profile(x["Contact LinkedIn URL"])
            out.writerow({**x, "Work Email": x["Work Email"] or results.get((who, "email")) or "",
                          "Phone": x["Phone"] or results.get((who, "phone")) or ""})  # fmt: skip
    os.replace(part, batch / "bought.csv")


def unread(item: str, sent: Mapping[str, object]) -> None:
    with UNREAD.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": datetime.now().isoformat(timespec="seconds"), "item": item, **sent}) + "\n")


def ask_seller(item: str, tool: str, extra: Sequence[str], lead: Row, address: str = ""
               ) -> tuple[dict[str, Any], dict[str, Any], float]:
    """One lookup: what it found, what the seller says about it, and what it cost in dollars."""
    asked = {"linkedin_url": lead["Contact LinkedIn URL"], "full_name": lead["Contact Name"],
             "domain": site(lead["Website"])}  # fmt: skip
    asked = {"email": address} if address else asked
    command = [str(REAL), "--json", "call", tool, "--data", json.dumps({k: v for k, v in asked.items() if v}), *extra]
    sent: dict[str, object] = {}
    try:
        ran = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)  # nosec B603
        sent = {"exit": ran.returncode, "out": ran.stdout, "err": ran.stderr}
        said = json.loads(ran.stdout)
        if 400 <= (said["_treg"].get("http_status") or 0) < 500 and said["_treg"].get("charged_micro") == 0:
            raise TurnedDown(f"the seller turned down this lookup and charged nothing. What it said is in {UNREAD}")
        cost = said["_treg"]["charged_micro"] / 1_000_000
        found, about = said["result"].get("output") or {}, {} if address else said["result"]["_treg"]
        about = {**about, "verification": dict(about.get("verification") or {})}
    except TurnedDown:
        unread(item, sent)
        raise
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError) as err:
        unread(item, sent or {"failed": type(err).__name__})
        raise Refused("stopped: the seller's answer to a lookup couldn't be read, so its cost isn't known. That person "
                      f"won't be looked up again. Its answer is in {UNREAD}. Check the Treg balance") from None
    return found, about, cost


def buy(item: str, lead: Row) -> tuple[str | None, float]:
    """One paid lookup: what it found (None unless every check on it holds) and what it cost in dollars."""
    # The seller turns down a phone lookup that carries the email option.
    extra = ["-H", f"X-Treg-Route-Max-Cost: {MAX[item]}"]
    extra += ["-H", "X-Treg-Route-Domain-Match: strict"] if item == "email" else []
    found, about, cost = ask_seller(item, f"treg.people.{item}.find", extra, lead)
    proof = about["verification"]
    good = about.get("outcome") == "hit" and proof.get("checked") is True
    if item == "email":
        good = good and proof.get("verdict") == "valid" and about.get("domain_match") is True
    else:
        good = good and proof.get("verdict") == "match" and found.get("line_type") != "switchboard"
    return (found.get(item) or None) if good else None, cost


def people(path: Path) -> tuple[list[Row], str]:
    """The people on a list, and the file's fingerprint."""
    try:
        raw = path.read_bytes()
        rows = list(csv.DictReader(raw.decode().splitlines()))
    except (OSError, UnicodeDecodeError, csv.Error):
        rows = []
    if not rows:
        raise Refused(f"{path.name} can't be read, or it names nobody")
    if any(not r.get(c) for r in rows for c in ("Website", "Contact Name")) or "Contact LinkedIn URL" not in rows[0]:
        raise Refused("a person on the list has no name or company website, or the LinkedIn column is missing")
    return rows, hashlib.sha256(raw).hexdigest()[:16]


def who_is(x: Row) -> str:
    return profile(x["Contact LinkedIn URL"]) or f"{words(x['Contact Name'])} at {site(x['Website'])}"


def states(item: str) -> dict[str, str]:
    """How each person's latest lookup of this kind ended."""
    return {e["who"]: e["state"] for e in ledger() if e["item"] == item}


def settled(x: Row, paid: bool) -> bool:
    """Whether there is nothing left to look up. A paid lookup may follow a free one that gave no working email."""
    who, had = who_is(x), looked_up()
    works = states("free check").get(who, states("free email").get(who)) in ("valid", "found")
    return bool(x.get("Work Email")) or (who, "email") in had or (works if paid else (who, "free email") in had)


def free_left(item: str, tool: str) -> int:
    """Free lookups left today by the seller's count, or by our own record of the last 24 hours if it gives none."""
    ran = subprocess.run([str(REAL), "--json", "catalog", "get", tool.partition(":")[0]],  # nosec B603
                         capture_output=True, text=True, timeout=60, check=False)  # fmt: skip
    if said := re.search(r'"daily_free"\s*:\s*\{[^{}]*?"left"\s*:\s*(\d+)', ran.stdout):
        return int(said.group(1))
    since = (datetime.now() - timedelta(days=1)).isoformat()
    done = [e["state"] for e in ledger() if e["item"] == item and e["at"] > since]
    return FREE_DAILY - done.count("started") + done.count("refused")


def approved(mark: str) -> float:
    """The most Donta allowed for this list. One yes, one run."""
    record = passed()
    if record.get("digest") != mark or not 0 <= time.time() - record.get("shown", 0) < ASK_MINUTES * 60:
        raise Refused("Donta wasn't asked about this price. Run it directly from Claude Code, on its own line")
    save(PASSED, {})
    return float(record["most"])


def missing(rows: Sequence[Row], item: str) -> list[Row]:
    """The people a paid run would look up."""
    if item == "email":
        return [x for x in rows if not settled(x, paid=True)]
    return [x for x in rows if not x.get("Work Phone") and (who_is(x), "phone") not in looked_up()]


def phones(path: Path, say: Say = print) -> int:
    """Phones for a list Donta opened, without the research: only the price is asked."""
    rows, mark = people(path)
    if mark not in PHONE_LISTS:
        raise Refused(f"Donta hasn't opened this list for phones ({mark}), or it changed since")
    if problems := faults():
        raise Refused(f"part of the gate is out of place ({problems[0]}). Run install again first")
    most_allowed, spent = approved(f"{mark} phone"), 0.0
    for x in missing(rows, "phone"):
        if spent + MAX["phone"] > most_allowed + 1e-9:
            raise Refused(f"stopped at ${spent:.2f}: the next lookup could pass what Donta approved")
        note(who=who_is(x), item="phone", state="started", batch=mark, most=MAX["phone"])
        try:
            number, cost = buy("phone", x)
        except TurnedDown as no:
            note(who=who_is(x), item="phone", state="refused", batch=mark, cost=0)
            say(f"{x['Contact Name']}: {no}")
            continue
        spent += cost
        note(who=who_is(x), item="phone", state="found" if number else "not found", batch=mark, cost=cost)
        write_found(path, {**x, "Work Phone": number or ""}, "-phones.csv")
        say(f"{x['Contact Name']}: {'found' if number else 'nothing usable found'}")
        if cost > MAX["phone"] + 1e-9:
            raise Refused(f"stopped: one phone cost ${cost:.2f}, over its ${MAX['phone']:.2f} cap")
    say(f"Spent ${spent:.2f} of the ${most_allowed:.2f} approved. The phones are in {path.stem}-phones.csv")
    return 0


def emails(path: Path, paid: bool = False, say: Say = print) -> int:
    """Emails for anyone on a list: no tier, no research. Only a paid lookup needs Donta's yes, on the price."""
    rows, mark = people(path)
    if problems := faults():
        raise Refused(f"part of the gate is out of place ({problems[0]}). Run install again first")
    item, tool, extra, most_allowed = "free email", "treg.people.email.find:free", [], 0.0
    if paid:
        most_allowed = approved(f"{mark} email")
        item, tool, extra = "email", "treg.people.email.find", ["-H", f"X-Treg-Route-Max-Cost: {MAX['email']}"]
    spent, no_in_a_row, left_today = 0.0, 0, None
    for n, x in enumerate(rows):
        who = who_is(x)
        if settled(x, paid):
            say(f"{x['Contact Name']}: already done")
            continue
        if not paid and left_today is None:
            left_today = free_left(item, tool)
        if left_today is not None and left_today < 1:
            say(f"Today's free lookups are used. {sum(not settled(y, paid) for y in rows[n:])} people are "
                "left: run this again tomorrow, or run `emails` to pay for them now")
            break
        if paid and spent + MAX["email"] > most_allowed + 1e-9:
            raise Refused(f"stopped at ${spent:.2f}: the next lookup could pass what Donta approved")
        note(who=who, item=item, state="started", batch=mark, most=MAX["email"] if paid else 0)
        try:  # a free lookup carries no options: it stops itself at a cent, and may turn down one it doesn't know
            found, about, cost = ask_seller("email", tool, extra, x)
        except TurnedDown as no:
            note(who=who, item=item, state="refused", batch=mark, cost=0)
            say(f"{x['Contact Name']}: {no}")
            no_in_a_row += 1
            if no_in_a_row == 3:
                raise Refused("stopped: the seller turned down 3 in a row") from None
            continue
        no_in_a_row, left_today = 0, None if left_today is None else left_today - 1
        spent += cost
        email, proof = found.get("email") or "", about["verification"]
        sure = proof.get("checked") is True and proof.get("verdict") == "valid" and about.get("domain_match") is True
        result = VALID if sure else "not confirmed: don't send"
        result = result if email else "nothing found"
        state = "not found" if not email else "found" if sure else "not confirmed"
        note(who=who, item=item, state=state, batch=mark, cost=cost)
        write_found(path, {**x, "Work Email": email, "Email Check": result, "Check Verdict": ""})
        say(f"{x['Contact Name']}: {result}")
        if cost > (MAX["email"] + 1e-9 if paid else 0):
            raise Refused(f"stopped: the seller charged ${cost:.4f}, more than this lookup should cost")
    check_emails(path, mark, say)
    say(f"Done, for ${spent:.2f}. The emails are in {path.with_name(path.stem + '-found.csv')}")
    return 0


def check_emails(path: Path, mark: str, say: Say) -> None:
    """The seller's free check on every address found but not confirmed. Its own verdict is kept beside ours."""
    out, item, tool = path.with_name(path.stem + "-found.csv"), "free check", "treg.people.email.verify:free"
    left_today = None
    for x in people(out)[0] if out.is_file() else []:
        who, email = who_is(x), x["Work Email"]
        if not email or x["Email Check"] == VALID or states(item).get(who, "refused") not in ("refused", "started"):
            continue
        left_today = free_left(item, tool) if left_today is None else left_today - 1
        if left_today < 1:
            say("Today's free checks are used. Run this again tomorrow for the rest")
            return
        note(who=who, item=item, state="started", batch=mark, most=0)
        found, _, cost = ask_seller(item, tool, (), x, email)
        verdict = str(found.get("status") or "no verdict")
        good = found.get("valid") is True and not re.search(r"(?i)accept.?all|catch|unknown|risky|invalid", verdict)
        at_home = email.rsplit("@", 1)[-1].casefold() == site(x["Website"])
        result = (VALID if at_home else "valid, but not on the company's domain: look twice") if good else "don't send"
        note(who=who, item=item, state="valid" if good else "not valid", batch=mark, cost=cost)
        write_found(path, {**x, "Email Check": result, "Check Verdict": verdict})
        say(f"{x['Contact Name']}: {result} ({verdict})")
        if cost:
            raise Refused(f"stopped: the seller charged ${cost:.4f} for a check that should be free")


def write_found(path: Path, row: Row, ending: str = "-found.csv") -> None:
    """One line per person in LIST-found.csv or LIST-phones.csv, saved whole after every lookup."""
    out = path.with_name(path.stem + ending)
    rows = {who_is(x): x for x in (people(out)[0] if out.is_file() else [])}
    rows[who_is(row)] = row
    part = out.with_name(out.name + ".part")
    with part.open("w", encoding="utf-8", newline="") as f:
        sheet = csv.DictWriter(f, list(row), extrasaction="ignore")
        sheet.writeheader()
        sheet.writerows(rows.values())
    os.replace(part, out)


# ---- the hook ----
# The seller's name as a word ("treg call", "treg.to", "treg.people.phone.find"), not inside "treg-to-clay".
SELLER = re.compile(r"(?<![\w-])treg(?![\w-]|\.(?:csv|md|txt|xlsx)\b)|x-treg-", re.IGNORECASE)
FREE_WORDS = {("balance",), ("catalog", "search"), ("catalog", "get"), ("--version",), ("--help",)}
# Two free looks at whether a detail is on file at all. They don't show that someone still works there.
FREE_LOOKS = {"contactout.people.phone.available", "contactout.people.work_email.available"}
FREE_TOOLS = {"balance", "call_result", "catalog_search", "catalog_get", "my_tools", "resources_list"}
CLAY_PAID = re.compile(r"(?i)clay.*__(add-(company|contact)-data-points|run_subroutine(_direct)?)\Z")
RUNNERS = re.compile(r"(?:.*/)?(?:python[\d.]*|bash|sh|zsh|dash|node|deno|bun|ruby|perl|osascript|uv|source|\.|env|"
                     r"nohup|time|xargs|exec|command|sudo)\Z")  # fmt: skip
# Commands that only show what is there. (rg is left out: it can start another program.)
LOOKS = {"ls", "cat", "head", "tail", "wc", "grep", "echo", "cd"}
DATA = {".csv", ".tsv", ".json", ".jsonl", ".md", ".txt"}
ORDER = re.compile(r"(?i)treg\.to/|\btreg\s+(--json\s+)?(call|topup)\b|x-treg-")  # a purchase, not just the name
# A Python script that names the seller is harmless only if it uses nothing but these: no programs, no internet.
QUIET = {"__future__", "collections", "csv", "dataclasses", "datetime", "functools", "hashlib", "io", "itertools",
         "json", "math", "pathlib", "re", "statistics", "string", "sys", "time", "typing", "unicodedata"}  # fmt: skip
LOUD = {"exec", "eval", "compile", "__import__", "getattr", "globals", "locals", "vars", "__builtins__", "modules",
        "__dict__", "__loader__", "breakpoint"}  # fmt: skip
NO = ("For emails, any tier, run `python3 %s free <list.csv>`, then `emails <list.csv>`. Phones are blocked until the "
      "research is in a batch folder and `check <folder>` passes; the README beside the gate says what it needs. Don't "
      "look for a way around this: tell Donta what is missing.")  # fmt: skip


def deny(why: str) -> tuple[str, str]:
    return "deny", f"{why} {NO % SELF}"


def free_words(args: Sequence[str]) -> bool:
    rest = [a for a in args if a != "--json"]
    look = (len(rest) == 4 and rest[0] == "call" and rest[1] in FREE_LOOKS and rest[2] == "--query"
            and rest[3].startswith("profile=https://"))  # fmt: skip
    return look or tuple(rest[:1]) in FREE_WORDS or tuple(rest[:2]) in FREE_WORDS


def steps_of(command: str) -> list[list[str]]:
    """The commands on a plain line, one list of words each. Nothing when the line holds more than plain commands."""
    line = command.replace("2>&1", "").replace("2>/dev/null", "")
    if re.search(r"[`$<>\n()\\]", line):
        return []
    try:
        lex = shlex.shlex(line, posix=True, punctuation_chars=";|&")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return []
    steps: list[list[str]] = [[]]
    for t in tokens:
        if t and set(t) <= set(";|&"):
            steps.append([])
        else:
            steps[-1].append(t)
    return [s for s in steps if s]


def looks_only(command: str) -> bool:
    """Only shows files: `ls`, `grep` and the like, with nothing written and no other program on the line."""
    steps = steps_of(command)
    return bool(steps) and all(s[0] in LOOKS for s in steps)


def free_command(command: str) -> bool:
    """True when every step that names the seller only looks. What else runs on the line is judged by `bad_script`."""
    steps = steps_of(command)
    for step in steps:
        if not any(SELLER.search(t) for t in step):
            if RUNNERS.match(step[0]) and "|" in command:
                return False  # `treg balance | sh` and the like
        elif step[0] in LOOKS:
            continue
        elif step[0] not in ("treg", str(TREG), "~/.local/bin/treg") or not free_words(step[1:]):
            return False
    return bool(steps)


def quiet(text: str) -> bool:
    """A Python script that can only read and write files: every import and name in it is one we know is harmless."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name.split(".")[0] not in QUIET for a in node.names):
            return False
        if isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").split(".")[0] not in QUIET):
            return False
        names = {getattr(node, "id", None), getattr(node, "attr", None), getattr(node, "name", None)}
        if names & LOUD or getattr(node, "attr", None) in QUIET:  # `csv.sys.modules` and the like
            return False
    return True


def read_script(path: Path) -> str:
    try:
        if path != TREG and path.is_file() and path.stat().st_size < 2_000_000:
            raw = path.read_bytes()
            return "" if b"\0" in raw[:4096] else raw.decode("utf-8", "replace")
    except (OSError, ValueError):
        pass
    return ""


def script_reaches(path: Path, data: bool, seen: set[Path]) -> bool:
    """Can this file, or a file it imports or runs, reach the seller?"""
    todo = [path]
    while todo:
        one = todo.pop()
        text = read_script(one)
        seen.add(one)
        if data:
            return bool(ORDER.search(text))
        if SELLER.search(text) and not (one.suffix == ".py" and quiet(text)):
            return True
        if one.suffix == ".py":
            for line in re.findall(r"(?m)^\s*(?:import|from)\s+([\w., ]+)", text):
                beside = [one.with_name(w.split(".")[0] + ".py") for w in re.split(r"[,\s]+", line) if w]
                todo += [p for p in beside if p not in seen]
        elif bad_script(text, str(one.parent), seen):
            return True  # a shell script that starts another one
    return False


def bad_script(command: str, cwd: str | None, seen: set[Path] | None = None) -> str:
    """The first file a command would run that can reach the seller, or whose name can't be worked out."""
    seen = set() if seen is None else seen
    command = command.replace("\n", " ; ")
    try:
        tokens = shlex.split(command.replace(";", " ; ").replace("|", " | ").replace("&", " & "), comments=False)
    except ValueError:
        tokens = command.split()
    here, known = Path(cwd or "."), {"HOME": str(HOME)}
    for n, t in enumerate(tokens):
        t = re.sub(r"\$(?:(\w+)|\{(\w+)\})", lambda m: known.get(m[1] or m[2], m[0]), t)
        if given := re.fullmatch(r"(?s)(\w+)=(.*)", t):  # W=/some/folder, used later on the line as $W
            known[given[1]] = given[2]
        path = Path(os.path.normpath(here / (t.replace("~", str(HOME), 1) if t.startswith("~/") else t)))
        first = n == 0 or tokens[n - 1] in (";", "|", "&", "&&", "||")
        if n and tokens[n - 1] == "cd":
            here = path
        before = [b for b in tokens[:n] if not b.startswith("-")]
        # A list handed to a script is data. The same file handed to `bash` or `xargs` is a script.
        started = any(RUNNERS.match(b) for b in before)
        if started and n and tokens[n - 1] == "-m":
            path = here / (t.replace(".", "/") + ".py")
        data = path.suffix.lower() in DATA and not RUNNERS.match(before[-1] if before else "")
        if started and re.search(r"[$`*?].*\.(py|sh|js|ts|rb|pl|command)\Z", t):
            return t
        if (first or started) and path not in seen and script_reaches(path, data, seen):
            return path.name
    return ""


def own_command(command: str) -> list[str] | None:
    """`python3 <gate> check|run|free|emails|phones|log|status ...` and nothing else on the line."""
    if re.search(r"[;|&`$<>\n()]", command):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    shapes = {"check": 1, "run": 2, "free": 1, "emails": 1, "phones": 1, "log": 0, "status": 0}
    if len(tokens) < 3 or tokens[1].replace("~", str(HOME), 1) != str(SELF) or shapes.get(tokens[2]) != len(tokens) - 3:
        return None
    if not re.fullmatch(r"(?:/usr/bin/|/opt/homebrew/bin/|/usr/local/bin/)?python3", tokens[0]):
        return None
    return tokens[2:]


def ask_run(digest: str, mode: str) -> tuple[str, str]:
    if LOCKED and digest not in ONCE:
        return deny(LOCKED)
    record = passed()
    if record.get("digest") != digest or time.time() - record.get("at", 0) > PASS_HOURS * 3600:
        return deny("This batch hasn't passed the gate in the last day.")
    if mode not in ("default", "acceptEdits", "auto", "plan"):
        return deny("This session can't show Donta the approval prompt, so it can't buy.")
    save(PASSED, {**record, "shown": time.time()})
    return "ask", (f"BUY LEADS? {', '.join(record['companies'])}. People: {', '.join(record['people'])}. "
                   f"The most it can cost: ${record['most']:.2f}. It can't be refunded. Every company passed the "
                   "research checks and the council's final verdict."
                   + (" Some signs rest on two databases agreeing, as you allowed." if digest in ONCE else ""))


def ask_price(item: str, path: Path, mode: str) -> tuple[str, str]:
    """The price of the emails or phones still missing, for Donta to allow."""
    try:
        rows, mark = people(path)
    except Refused as why:
        return deny(str(why))
    if item == "phone" and mark not in PHONE_LISTS:
        return deny(f"Donta hasn't opened this list for phones ({mark}).")
    names = [x["Contact Name"] for x in missing(rows, item)]
    if not names:
        return deny(f"Everyone on this list already has their {item} or was already looked up.")
    if mode not in ("default", "acceptEdits", "auto", "plan"):
        return deny("This session can't show Donta the price, so it can't buy.")
    cost = len(names) * MAX[item]
    save(PASSED, {"digest": f"{mark} {item}", "shown": time.time(), "most": cost})
    return "ask", (f"BUY {len(names)} {item.upper()}S? The most it can cost: ${cost:.2f}. Only {item}s. "
                   f"People: {', '.join(names)}.")  # fmt: skip


GUARDED = (str(BASE), ".hilkane/buy-gate", "hilkane/buy-gate")
SWITCHES = re.compile(r"\.claude/settings(\.local)?\.json|\.claude\.json|\.config/treg|disableAllHooks")


def decide(event: dict[str, Any]) -> Answer:
    tool, given, mode = event["tool_name"], event.get("tool_input") or {}, event.get("permission_mode", "")
    if tool.startswith("mcp__"):
        if "treg" in tool.casefold():
            return None if tool.rsplit("__", 1)[-1] in FREE_TOOLS else deny("This can spend lead money.")
        return deny("This can spend Clay credits.") if CLAY_PAID.search(tool) else None
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = os.path.realpath(os.path.expanduser(str(given.get("file_path") or given.get("notebook_path") or "")))
        if path.startswith(os.path.realpath(BASE) + os.sep) or path == os.path.realpath(TREG):
            return deny("That file is part of the buy gate.")
        if SWITCHES.search(path):
            return "ask", "This edits a settings file that can switch off the lead-buying gate. Allow it?"
        return None
    if tool == "WebFetch":
        return deny("This calls the lead seller.") if "treg.to/call" in str(given.get("url")) else None
    command = str(given.get("command") or "")
    if own := own_command(command):
        if own[0] in ("emails", "phones"):
            return ask_price(own[0][:-1], Path(event.get("cwd") or ".", os.path.expanduser(own[1])), mode)
        return ask_run(own[2], mode) if own[0] == "run" else None
    plain = re.sub(r"['\"\\]", "", command)
    if change := re.fullmatch(r"(?:/usr/bin/)?python3 [\w./~ -]*gate\.py (install|uninstall)", plain.strip()):
        if mode not in ("default", "acceptEdits", "auto", "plan"):
            return deny("This session can't show Donta the prompt, so it can't change the gate.")
        return "ask", ("Switch OFF the gate that blocks lead purchases?" if change.group(1) == "uninstall" else
                       "Replace the lead-buying gate with another version of it?")  # fmt: skip
    if any(g in plain for g in GUARDED) and not looks_only(command):
        return deny("That is part of the buy gate.")
    if SWITCHES.search(plain) and not (".config/treg" not in plain and looks_only(command)):
        return "ask", ("This touches a settings file that can switch off the lead-buying gate, or holds its token. "
                       "Allow it?")  # fmt: skip
    if SELLER.search(plain) and not free_command(command):
        return deny("This can reach the paid lead seller.")
    if name := bad_script(command, event.get("cwd")):
        return deny(f"{name}, or a file it uses, may reach the paid lead seller. If its name holds a variable I can't "
                    "work out, write the whole path instead.")  # fmt: skip
    return None


def hook(raw: str) -> str:
    try:
        answer = decide(json.loads(raw))
    except Exception as err:  # a gate that breaks must stay shut, but only around lead buying and itself
        near = re.search(r"(?i)treg|clay|buy-gate", raw)
        answer = deny(f"The gate itself failed ({type(err).__name__}).") if near else None
    if answer:
        return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": answer[0],
                                                  "permissionDecisionReason": answer[1]}})  # fmt: skip
    return ""


# ---- switching it on and off ----
MATCH = "Bash|Monitor|Write|Edit|MultiEdit|NotebookEdit|WebFetch|mcp__.*([Tt][Rr][Ee][Gg]|[Cc][Ll][Aa][Yy]).*"


def entry() -> dict[str, Any]:
    command = f"/usr/bin/python3 {shlex.quote(str(SELF))} hook"
    return {"matcher": MATCH, "hooks": [{"type": "command", "command": command, "timeout": 20, "onFailure": "block"}]}


def settings() -> dict[str, Any]:
    try:
        found: dict[str, Any] = json.loads(SETTINGS.read_text(encoding="utf-8"))
        rules = found.get("hooks", {}).get("PreToolUse", [])
        if not isinstance(rules, list):
            raise ValueError
        return found
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        raise Refused(f"{SETTINGS} can't be read, so nothing was changed") from None


def others(found: dict[str, Any]) -> list[Any]:
    return [e for e in found.get("hooks", {}).get("PreToolUse", []) if str(SELF) not in json.dumps(e)]


STAND_IN = """#!/bin/sh
# The buy gate's stand-in for treg: free looks go through, anything that can spend does not.
exec /usr/bin/python3 {gate} stand-in "$@"
"""


def install(say: Say = print) -> int:
    found = settings()
    BASE.mkdir(parents=True, exist_ok=True)
    if Path(__file__).resolve() != SELF.resolve():
        part = SELF.with_name("gate.py.part")
        shutil.copyfile(__file__, part)
        os.replace(part, SELF)
        guide = Path(__file__).with_name("README.md")
        if guide.is_file():
            shutil.copyfile(guide, SELF.with_name("README.md"))
    if TREG.exists() and "stand-in" not in head(TREG):
        if TREG.is_symlink():
            REAL.unlink(missing_ok=True)
            REAL.symlink_to(TREG.resolve())
        else:
            shutil.copy2(TREG, REAL)
        part = TREG.with_name("treg.part")
        part.write_text(STAND_IN.format(gate=shlex.quote(str(SELF))), encoding="utf-8")
        part.chmod(0o755)
        os.replace(part, TREG)
    if SETTINGS.is_file() and not (BASE / "settings-before.json").exists():
        shutil.copy2(SETTINGS, BASE / "settings-before.json")
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    save(SETTINGS, {**found, "hooks": {**found.get("hooks", {}), "PreToolUse": [*others(found), entry()]}})
    return status(say)


def uninstall(say: Say = print) -> int:
    found = settings()
    if found:
        save(SETTINGS, {**found, "hooks": {**found.get("hooks", {}), "PreToolUse": others(found)}})
    if REAL.exists() and "stand-in" in head(TREG):
        if REAL.is_symlink():
            target = REAL.resolve()
            TREG.unlink()
            TREG.symlink_to(target)
            REAL.unlink()
        else:
            os.replace(REAL, TREG)
    say("The buy gate is OFF.")
    return 0


def head(path: Path) -> str:
    try:
        with path.open("rb") as f:
            return f.read(400).decode("utf-8", "replace")
    except OSError:
        return ""


def faults() -> list[str]:
    """What is out of place. An update of treg itself can put the real command back over the stand-in."""
    wrong = []
    if entry() not in settings().get("hooks", {}).get("PreToolUse", []):
        wrong.append("Claude Code isn't set to ask the gate")
    if settings().get("disableAllHooks"):
        wrong.append("Claude Code has all hooks switched off")
    if "stand-in" not in head(TREG) or not os.access(REAL, os.X_OK):
        wrong.append("the treg command isn't behind the gate; an update may have replaced it")
    trial = json.dumps({"tool_name": "Bash", "permission_mode": "auto", "tool_input": {"command": "treg call trial"}})
    ran = subprocess.run(["/usr/bin/python3", str(SELF), "hook"], input=trial,  # nosec B603
                         capture_output=True, text=True, check=False)  # fmt: skip
    if '"deny"' not in ran.stdout:
        wrong.append("a trial purchase wasn't blocked")
    return wrong


def status(say: Say = print) -> int:
    wrong = faults()
    for w in wrong:
        say(f"PROBLEM: {w}")
    say("The buy gate is ON: a trial purchase was blocked." if not wrong else "The buy gate is NOT fully on.")
    return 1 if wrong else 0


def stand_in(argv: list[str]) -> int:
    if free_words(argv):
        os.execv(str(REAL), ["treg", *argv])  # nosec B606
    raise Refused(NO % SELF)


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["hook"]:
            print(hook(sys.stdin.read()))
            return 0
        if argv[:1] == ["stand-in"]:
            return stand_in(argv[1:])
        if len(argv) == 2 and argv[0] == "check":
            return check(Path(argv[1]))
        if len(argv) == 2 and argv[0] in ("free", "emails"):
            return emails(Path(argv[1]), argv[0] == "emails")
        if len(argv) == 2 and argv[0] == "phones":
            return phones(Path(argv[1]))
        if len(argv) == 3 and argv[0] == "run":
            return run(Path(argv[1]), argv[2])
        if argv == ["log"]:
            print("\n".join(json.dumps(e) for e in ledger()) or "Nothing was bought through the gate yet.")
            return 0
        if argv in (["install"], ["uninstall"], ["status"]):
            return {"install": install, "uninstall": uninstall, "status": status}[argv[0]]()
        print(__doc__)
        return 2
    except Refused as why:
        print(f"REFUSED: {why}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
