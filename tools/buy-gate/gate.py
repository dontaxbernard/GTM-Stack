#!/usr/bin/env python3
"""The buy gate: no lead's email or phone is paid for until the research is done, the council said buy, and Donta
pressed yes. Python 3.9+, nothing to install.

    gate.py check BATCH           judge a batch folder. Buys nothing.
    gate.py run BATCH DIGEST      buy a batch that passed. Claude Code shows Donta the companies and the most it can
                                  cost, and nothing is bought unless Donta allows it.
    gate.py log                   what was bought through the gate
    gate.py status                is the gate on, and is every part of it in place
    gate.py install | uninstall   switch it on or off for Claude Code on this computer
    gate.py hook                  what Claude Code runs before each tool (reads JSON, answers JSON)

README.md says what goes in a batch folder, what passes and what the gate can't stop.
"""

from __future__ import annotations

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
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

Row = dict[str, str]
Numbered = Sequence[tuple[int, Row]]
Opener = Callable[[str], Optional[str]]
Say = Callable[[str], None]
Buyer = Callable[[str, Row], tuple[Optional[str], Optional[float]]]
Answer = Optional[tuple[str, str]]  # ("deny" or "ask", why), or None to let Claude Code carry on as usual

HOME = Path(os.environ.get("BUY_GATE_HOME") or Path.home())  # tests point it at a made-up home folder
BASE = HOME / ".hilkane" / "buy-gate"
SELF, REAL, PASSED, LEDGER = BASE / "gate.py", BASE / "treg-real", BASE / "passed.json", BASE / "ledger.jsonl"
TREG, SETTINGS = HOME / ".local" / "bin" / "treg", HOME / ".claude" / "settings.json"

# ---- Donta's bar (project notes: icp-challenge, supplier-swaps, treg-to-clay) ----
SALES = (10.0, 50.0)  # yearly sales, $ millions
STAFF = (20.0, 200.0)
REPS = (4.0, 20.0)
STATES = {"CA", "OR", "WA", "AZ", "CO", "NV", "TX"}
OWNERS = {"family", "founder", "employees", "owner-run"}
SIGNALS = {"bought a company": 3, "switched systems": 3, "sales job open": 3, "two salespeople left": 3,
           "new owner or leader": 2, "service trouble": 2, "long-time salesperson left": 1, "price increase": 1}  # fmt: skip
STRONG = 5  # points a company needs, from at least two different signals, one of them worth 3. PROVISIONAL until the
#             council rules on it (December 25, 2026)
JOB_OPEN = 60  # a sales job counts as a signal once it has been open this many days
RECENT = 365  # only a signal from the last 12 months counts
FRESH = 7  # days since a page was looked at: "still works there" must be about now
PEOPLE = 2  # confirmed people per company
MAX = {"email": 0.06, "phone": 0.20}  # the most one lookup may cost, in dollars; passed to the seller as its cap
BATCH_MAX = 5.00
PASS_HOURS = 24
ASK_MINUTES = 30
# While this says anything, no batch can be bought, whatever it scores. Empty it once the final rules are in and shown.
LOCKED = "Buying is locked until the council's final rules are in the gate and Donta has seen the test results."
LEADER = re.compile(r"\b(owner|co-?owner|founder|co-?founder|president|ceo|chief executive officer|managing partner)\b")
NOT_LEADER = re.compile(r"\bvice president\b|\bassistant to (president|ceo|owner)\b")
GONE = re.compile(r"\b(former|formerly|ex|previous|previously|past|retired|until|interim|acting)\b")
SHORT = {"vp": "vice president", "svp": "senior vice president", "ceo": "chief executive officer", "gm":
         "general manager", "cro": "chief revenue officer", "coo": "chief operating officer", "dir": "director",
         "mgr": "manager"}  # fmt: skip
FILES = {
    "companies.csv": ("Account", "Website"),
    "evidence.csv": ("Website", "Check", "Contact Name", "Value", "Quote", "Source URL", "Checked On", "Happened On",
                     "Why It Matters"),
    "leads.csv": ("Account", "Website", "Contact Name", "Contact Title", "Contact LinkedIn URL", "Work Email",
                  "Phone"),
    "proof.csv": ("Account", "Contact Name", "Source", "Source URL", "Checked On", "Name Seen",
                  "Company Website Seen", "Title Seen", "Still There"),
}  # fmt: skip
CHECKS = {"owner", "sales", "staff", "sales team", "software team", "reorders", "state", "signal"}
COUNCIL = ("responses-named.md", "reviews.md", "verdict.md")


class Refused(Exception):
    """Said to the person as it is. Nothing was bought when this is raised before a run starts."""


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


def in_range(rows: Sequence[Row], limits: tuple[float, float], name: str) -> list[str]:
    """Two different sources fully inside the range. One source outside it needs three inside; two outside never pass."""
    inside: set[str] = set()
    outside: set[str] = set()
    wrong = []
    for r in rows:
        got = span(r["Value"])
        if got is None:
            wrong.append(f"{name}: '{r['Value']}' isn't a number or a range like 10-25")
        elif limits[0] <= got[0] and got[1] <= limits[1]:
            inside.add(host_key(r["Source URL"]))
        elif got[1] < limits[0] or got[0] > limits[1]:
            outside.add(host_key(r["Source URL"]))
    inside -= outside
    need = 3 if outside else 2
    if len(outside) > 1 or len(inside) < need:
        wrong.append(f"{name} not settled: {len(inside)} source(s) inside {limits[0]:g}-{limits[1]:g}, "
                     f"{len(outside)} outside, {need} inside needed")  # fmt: skip
    return wrong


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


def quoted(rows: Sequence[Row], opener: Opener, name: str) -> list[str]:
    """At least one of these rows must have a page that opens now and holds the words copied from it."""
    for r in rows:
        page = opener(r["Source URL"])
        if page is not None and f" {words(r['Quote'])} " in f" {page} ":
            return []
    return [f"{name}: I opened its page(s) and couldn't find the quoted words"]


def judge_company(home: str, evidence: Numbered, leads: Sequence[Row], proof: Numbered, today: date,
                  opener: Opener) -> list[str]:
    why: list[str] = []
    good: dict[str, list[Row]] = {c: [] for c in CHECKS}
    for n, r in evidence:
        where = f"evidence row {n}"
        if r["Check"] not in CHECKS:
            why.append(f"{where}: '{r['Check']}' isn't a check I know")
        elif not r["Source URL"].startswith("https://") or not host_key(r["Source URL"]):
            why.append(f"{where} ({r['Check']}) has no https page to prove it")
        elif len(words(r["Quote"]).split()) < 3 and r["Check"] in ("owner", "signal", "reorders"):
            why.append(f"{where} ({r['Check']}) needs at least 3 words copied from its page")
        elif stale := fresh(r, today, f"{where} ({r['Check']})"):
            why.append(stale)
        else:
            good[r["Check"]].append(r)

    owners = {r["Value"].casefold() for r in good["owner"]}
    if not owners:
        why.append("who owns it isn't confirmed")
    elif bad := owners - OWNERS:
        why.append(f"owner is '{sorted(bad)[0]}', not a family, a founder or its employees")
    else:
        why += quoted(good["owner"], opener, "owner")
    why += in_range(good["sales"], SALES, "yearly sales ($ millions)")
    why += in_range(good["staff"], STAFF, "staff")
    reps = [span(r["Value"]) for r in good["sales team"]]
    if not reps or any(g is None or g[0] < REPS[0] or g[1] > REPS[1] for g in reps):
        why.append(f"no confirmed sales team of {REPS[0]:g} to {REPS[1]:g} people")
    if any(r["Value"].casefold() != "none found" for r in good["software team"]):
        why.append("it has, or may have, its own software or sales-systems people")
    if len({host_key(r["Source URL"]) for r in good["software team"]}) < 2:
        why.append("in-house software people not looked for in two different places")
    if not any(r["Value"].casefold() == "yes" and host_key(r["Source URL"]) == host_key(home)
               for r in good["reorders"]):  # fmt: skip
        why.append("no page of its own shows it sells things businesses reorder")
    if not good["state"] or any(r["Value"].upper() not in STATES for r in good["state"]):
        why.append("not confirmed in a state we sell in")

    if len({profile(x["Contact LinkedIn URL"]) for x in leads} - {""}) < PEOPLE:
        why.append(f"needs {PEOPLE} different people, each with their own LinkedIn page")
    titles = [words(x["Contact Title"]) for x in leads]
    if not any(LEADER.search(NOT_LEADER.sub("", t)) for t in titles):
        why.append("nobody on it is the owner, president or CEO")
    signals: list[Row] = []
    for x in leads:
        who = x["Contact Name"]
        why += judge_person(x, home, [(n, p) for n, p in proof if words(p["Contact Name"]) == words(who)], today)
        mine = [r for r in good["signal"] if words(r["Contact Name"]) == words(who)]
        held = [s for r in mine if (s := signal_wrong(r, today))]
        ok = [r for r in mine if not signal_wrong(r, today)]
        signals += ok
        if not ok:
            why.append(f"{who}: " + (held[0] if held else "no dated signal that matters to them"))
    kinds = {r["Value"].casefold() for r in signals}
    points = sum(SIGNALS[k] for k in kinds)
    if len(kinds) < 2 or points < STRONG or max(SIGNALS[k] for k in kinds) < 3:
        why.append(f"signals too weak: {len(kinds)} different, {points} points. It takes 2 different ones, {STRONG} "
                   "points, and one worth 3")  # fmt: skip
    for kind in sorted(kinds):
        why += quoted([r for r in signals if r["Value"].casefold() == kind], opener, f"signal '{kind}'")
    return why


def signal_wrong(r: Row, today: date) -> str:
    happened = day(r["Happened On"])
    if r["Value"].casefold() not in SIGNALS:
        return f"'{r['Value']}' isn't one of our signals"
    if happened is None or happened > today:
        return "the signal has no confirmed date"
    age = (today - happened).days
    if age > RECENT:
        return "the signal is over a year old"
    if r["Value"].casefold() == "sales job open" and age < JOB_OPEN:
        return f"the sales job counts from {happened + timedelta(days=JOB_OPEN)}, not yet"
    if len(r["Why It Matters"].split()) < 6:
        return "the signal doesn't say why it matters to them and what we'd offer"
    return ""


def judge_person(x: Row, home: str, proof: Numbered, today: date) -> list[str]:
    who, own, clay = x["Contact Name"], False, False
    why: list[str] = []
    sources: set[str] = set()
    if len(words(who).split()) < 2 or len(words(who).split()[-1]) < 2:
        return [f"{who or 'someone'}: no full name"]
    if not x["Contact Title"] or not profile(x["Contact LinkedIn URL"]):
        return [f"{who}: no job title or no LinkedIn page of their own"]
    for n, p in proof:
        where = f"{who}, proof row {n}"
        searched = not p["Source URL"] and p["Source"].casefold().startswith("clay")  # a search has no page of its own
        if stale := fresh(p, today, where):
            why.append(stale)
        elif p["Still There"].casefold() != "yes" or GONE.search(words(p["Title Seen"])):
            why.append(f"{where}: doesn't show them still working there")
        elif words(p["Name Seen"]) != words(who):
            why.append(f"{where}: shows another name")
        elif host_key(p["Company Website Seen"]) != host_key(home):
            why.append(f"{where}: doesn't show this company's website")
        elif words(p["Title Seen"]) != words(x["Contact Title"]):
            why.append(f"{where}: shows another job title ({p['Title Seen']})")
        elif searched:
            clay = True
        elif not p["Source URL"].startswith("https://"):
            why.append(f"{where}: has no page address")
        elif host_key(p["Source URL"]) == "linkedin.com":
            why.append(f"{where}: LinkedIn pages are never opened, so one can't be proof")
        else:
            sources.add(host_key(p["Source URL"]))
            own = own or host_key(p["Source URL"]) == host_key(home)
    if len(sources) + clay < (2 if own else 3) or not (own or clay):
        why.append(f"{who}: still working there isn't proven. It takes the company's own site and one more source, or "
                   "a Clay search and two other sites")  # fmt: skip
    return why


def needs(lead: Row) -> list[str]:
    return [i for i, column in (("email", "Work Email"), ("phone", "Phone")) if not lead[column]]


def most(leads: Sequence[Row]) -> float:
    return round(sum(MAX[i] for x in leads for i in needs(x)), 2)


def judge(batch: Path, today: date, opener: Opener = open_page
          ) -> tuple[dict[str, list[str]], list[str], dict[str, list[Row]], str]:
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
    wanted = {(profile(x["Contact LinkedIn URL"]), i) for x in data["leads.csv"] for i in needs(x)}
    if bought := {e["who"] for e in ledger() if (e["who"], e["item"]) in wanted}:
        whole.append(f"already paid for before: {len(bought)} person(s) ({sorted(bought)[0]}). Use what we have")
    if most(data["leads.csv"]) > BATCH_MAX:
        whole.append(f"it could cost ${most(data['leads.csv']):.2f}; one batch may not pass ${BATCH_MAX:.2f}")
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
        why = judge_company(
            home, [(n, r) for n, r in enumerate(data["evidence.csv"], 2) if site(r["Website"]) == home], leads,
            [(n, p) for n, p in enumerate(data["proof.csv"], 2) if p["Account"] == company["Account"]], today, opener)  # fmt: skip
        ruling = rulings.get(home)
        if not wrong and (ruling is None or ruling.get("ruling") != "buy" or ruling["holds"]):
            why.append("the council didn't clear it: " + (
                "no ruling" if ruling is None else f"ruling '{ruling.get('ruling')}', {len(ruling['holds'])} open hold(s)"))
        found[company["Account"]] = why
    return found, whole, data, digest


# ---- buying ----
def ledger() -> list[dict[str, Any]]:
    try:
        return [json.loads(line) for line in LEDGER.read_text(encoding="utf-8").splitlines()]
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise Refused(f"the list of past purchases ({LEDGER}) can't be read, so I can't tell what was already bought") from None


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


def check(batch: Path, say: Say = print, opener: Opener | None = None) -> int:
    found, whole, data, digest = judge(batch, date.today(), opener or open_page)
    good = [name for name, why in found.items() if not why]
    for name, why in found.items():
        say(f"{'PASS' if not why else 'FAIL'}  {name}")
        for w in why:
            say(f"        - {w}")
    for w in whole:
        say(f"FAIL  whole batch: {w}")
    say(f"Research digest for the council: {digest}")
    if whole or len(good) < len(found):
        say(f"BLOCKED: {len(good)} of {len(found)} companies pass. Nothing can be bought until every one does. Fix it, "
            "or take the company out of the batch.")  # fmt: skip
        return 1
    if not most(data["leads.csv"]):
        say("Nothing to buy: we already hold every email and phone.")
        return 1
    people = [f"{x['Contact Name']} ({x['Account']})" for x in data["leads.csv"] if needs(x)]
    say(f"PASSED: {', '.join(good)}. The most it can cost: ${most(data['leads.csv']):.2f}.")
    if SELF.is_file():
        save(PASSED, {"digest": digest, "at": time.time(), "companies": good, "people": people,
                      "most": most(data["leads.csv"]), "shown": 0})  # fmt: skip
        say(f"Next, on its own line, with a 10-minute limit: python3 {SELF} run {shlex.quote(str(batch.resolve()))} {digest}")
    else:
        say("The gate isn't installed on this computer, so nothing can be bought from here.")
    return 0


def run(batch: Path, digest: str, say: Say = print, buyer: Buyer | None = None) -> int:
    if LOCKED:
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
    done, spent = {(e["who"], e["item"]) for e in ledger()}, 0.0
    results: dict[tuple[str, str], str | None] = {}
    buyer = buyer or buy
    for home in dict.fromkeys(site(x["Website"]) for x in data["leads.csv"]):
        leads = [x for x in data["leads.csv"] if site(x["Website"]) == home]
        for item in ("email", "phone"):  # every email first: a company with one missing isn't worth its phones
            if item == "phone" and any(not (x["Work Email"] or results.get((profile(x["Contact LinkedIn URL"]), "email")))
                                       for x in leads):  # fmt: skip
                say(f"{leads[0]['Account']}: an email is missing or not valid, so its phones were not bought")
                continue
            for x in leads:
                who = profile(x["Contact LinkedIn URL"])
                if item not in needs(x) or (who, item) in done:
                    continue
                if spent + MAX[item] > record["most"] + 1e-9:
                    raise Refused(f"stopped at ${spent:.2f}: the next lookup could pass what Donta approved")
                note(who=who, item=item, state="started", batch=digest, most=MAX[item])
                value, cost = buyer(item, x)
                spent += MAX[item] if cost is None else cost
                note(who=who, item=item, state="found" if value else "not found", batch=digest, cost=cost)
                if cost is not None and cost > MAX[item] + 1e-9:
                    raise Refused(f"stopped: one {item} cost ${cost:.2f}, over its ${MAX[item]:.2f} cap")
                results[who, item] = value
                say(f"{x['Contact Name']}, {item}: {'found' if value else 'nothing usable found'}")
                keep(batch, data["leads.csv"], results)
    say(f"Spent ${spent:.2f} of the ${record['most']:.2f} approved.")
    return 0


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


def buy(item: str, lead: Row) -> tuple[str | None, float]:
    """One paid lookup: what it found (None unless every check on it holds) and what it cost in dollars."""
    asked = {"linkedin_url": lead["Contact LinkedIn URL"], "full_name": lead["Contact Name"], "domain": site(lead["Website"])}
    command = [str(REAL), "--json", "call", f"treg.people.{item}.find", "--data", json.dumps(asked),
               "-H", f"X-Treg-Route-Max-Cost: {MAX[item]}", "-H", "X-Treg-Route-Domain-Match: strict"]  # fmt: skip
    try:
        ran = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)  # nosec B603
        said = json.loads(ran.stdout)
        cost = said["_treg"]["charged_micro"] / 1_000_000
        found, about = said["result"].get("output") or {}, said["result"]["_treg"]
        proof = about.get("verification") or {}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        raise Refused("stopped: the seller's answer to a lookup couldn't be read, so its cost isn't known. That person "
                      "won't be looked up again. Check the Treg balance") from None  # fmt: skip
    good = about.get("outcome") == "hit" and proof.get("checked") is True
    if item == "email":
        good = good and proof.get("verdict") == "valid" and about.get("domain_match") is True
    else:
        good = good and proof.get("verdict") == "match" and found.get("line_type") != "switchboard"
    return (found.get(item) or None) if good else None, cost


# ---- the hook ----
# The seller's name as a word ("treg call", "treg.to", "treg.people.phone.find"), not inside "treg-to-clay".
SELLER = re.compile(r"(?<![\w-])treg(?![\w-]|\.(?:csv|md|txt|xlsx)\b)|x-treg-", re.IGNORECASE)
FREE_WORDS = {("balance",), ("catalog", "search"), ("catalog", "get"), ("--version",), ("--help",)}
# Two free looks at whether a detail is on file at all. They don't show that someone still works there.
FREE_LOOKS = {"contactout.people.phone.available", "contactout.people.work_email.available"}
FREE_TOOLS = {"balance", "catalog_search", "catalog_get", "my_tools", "resources_list"}
CLAY_PAID = re.compile(r"(?i)clay.*__(add-(company|contact)-data-points|run_subroutine(_direct)?)\Z")
RUNNERS = re.compile(r"(?:.*/)?(?:python[\d.]*|bash|sh|zsh|dash|node|deno|bun|ruby|perl|osascript|uv|source|\.|env|"
                     r"nohup|time|xargs|exec|command|sudo)\Z")  # fmt: skip
NO = ("Lead buying is blocked. Put the research in a batch folder and run `python3 %s check <folder>`; the README beside "
      "the gate says what it needs. Don't look for a way around this: tell Donta what is missing.")  # fmt: skip


def deny(why: str) -> tuple[str, str]:
    return "deny", f"{why} {NO % SELF}"


def free_words(args: Sequence[str]) -> bool:
    rest = [a for a in args if a != "--json"]
    look = (len(rest) == 4 and rest[0] == "call" and rest[1] in FREE_LOOKS and rest[2] == "--query"
            and rest[3].startswith("profile=https://"))  # fmt: skip
    return look or tuple(rest[:1]) in FREE_WORDS or tuple(rest[:2]) in FREE_WORDS


def free_command(command: str) -> bool:
    """True when every step is a free look at the seller, or has nothing to do with it."""
    if re.search(r"[`$<>\n()\\]", command.replace("2>&1", "").replace("2>/dev/null", "")):
        return False
    try:
        lex = shlex.shlex(command.replace("2>&1", "").replace("2>/dev/null", ""), posix=True, punctuation_chars=";|&")
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return False
    steps: list[list[str]] = [[]]
    for t in tokens:
        if t and set(t) <= set(";|&"):
            steps.append([])
        else:
            steps[-1].append(t)
    for step in steps:
        if not any(SELLER.search(t) for t in step):
            if step and RUNNERS.match(step[0]):
                return False  # `treg balance | sh` and the like
            continue
        if step[0] not in ("treg", str(TREG), "~/.local/bin/treg"):
            return False
        if not free_words(step[1:]):
            return False
    return True


def scripts(command: str, cwd: str | None) -> Iterator[str]:
    """The text of each script file a command would run."""
    try:
        tokens = shlex.split(command.replace(";", " ; ").replace("|", " | ").replace("&", " & "), comments=False)
    except ValueError:
        tokens = command.split()
    for n, t in enumerate(tokens):
        path = Path(cwd or ".") / Path(t.replace("~", str(HOME), 1) if t.startswith("~/") else t)
        try:
            first = n == 0 or tokens[n - 1] in (";", "|", "&", "&&", "||")
            started = any(RUNNERS.match(b) for b in tokens[:n])
            if (first or started) and path != TREG and path.is_file() and path.stat().st_size < 2_000_000:
                raw = path.read_bytes()
                if b"\0" not in raw[:4096]:
                    yield raw.decode("utf-8", "replace")
        except (OSError, ValueError):
            continue


def own_command(command: str) -> list[str] | None:
    """`python3 <gate> check|run|log|status ...` and nothing else on the line."""
    if re.search(r"[;|&`$<>\n()]", command):
        return None
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    shapes = {"check": 1, "run": 2, "log": 0, "status": 0}
    if (len(tokens) < 3 or not re.fullmatch(r"(?:/usr/bin/|/opt/homebrew/bin/|/usr/local/bin/)?python3", tokens[0])
            or tokens[1].replace("~", str(HOME), 1) != str(SELF) or shapes.get(tokens[2]) != len(tokens) - 3):  # fmt: skip
        return None
    return tokens[2:]


def ask_run(digest: str, mode: str) -> tuple[str, str]:
    if LOCKED:
        return deny(LOCKED)
    record = passed()
    if record.get("digest") != digest or time.time() - record.get("at", 0) > PASS_HOURS * 3600:
        return deny("This batch hasn't passed the gate in the last day.")
    if mode not in ("default", "acceptEdits", "auto", "plan"):
        return deny("This session can't show Donta the approval prompt, so it can't buy.")
    save(PASSED, {**record, "shown": time.time()})
    return "ask", (f"BUY LEADS? {', '.join(record['companies'])}. People: {', '.join(record['people'])}. "
                   f"The most it can cost: ${record['most']:.2f}. It can't be refunded. Every company passed the "
                   "research checks and the council's final verdict.")  # fmt: skip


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
        return ask_run(own[2], mode) if own[0] == "run" else None
    plain = re.sub(r"['\"\\]", "", command)
    if change := re.fullmatch(r"(?:/usr/bin/)?python3 [\w./~ -]*gate\.py (install|uninstall)", plain.strip()):
        if mode not in ("default", "acceptEdits", "auto", "plan"):
            return deny("This session can't show Donta the prompt, so it can't change the gate.")
        return "ask", ("Switch OFF the gate that blocks lead purchases?" if change.group(1) == "uninstall" else
                       "Replace the lead-buying gate with another version of it?")  # fmt: skip
    if any(g in plain for g in GUARDED):
        return deny("That is part of the buy gate.")
    if SWITCHES.search(plain):
        return "ask", "This touches a settings file that can switch off the lead-buying gate, or holds its token. Allow it?"
    if SELLER.search(plain) and not free_command(command):
        return deny("This can reach the paid lead seller.")
    if any(SELLER.search(text) for text in scripts(command, event.get("cwd"))):
        return deny("A script in this command can reach the paid lead seller.")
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
