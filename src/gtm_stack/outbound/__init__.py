"""Outbound: turn fresh intent signals into leads a rep can work today. Nothing is written without a person's yes.

Each signal passes the stages below in order; one that stops is counted under that stage's name, so the counts
always add up to the number of signals. Leads get an owner (round robin when the CRM has none) and a templated
three-step sequence, which must pass the copy checks. Enrichment (a Clay-shaped mock, `enrichment.MockEnrichment`)
and the CRM (a mock) are called through the guard (`core`): the lookup is a declared read, the enrollment a
declared write that needs a person.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any
from urllib.parse import quote

from gtm_stack import core as guard
from gtm_stack import crm, enrichment, scoring
from gtm_stack import evals as ev
from gtm_stack.data import sample_data
from gtm_stack.outbound import lists
from gtm_stack.quality import checks as dq
from gtm_stack.quality.dedupe import base_domain

POLICY = guard.Policy(reads={"enrichment": frozenset({"company_lookup"})},
                      writes={"crm": frozenset({"enroll_sequence"})})  # fmt: skip
QUALIFY_AT = 60
TOUCH_COOLDOWN = timedelta(days=30)
LIST = "list"  # the signal kind of a lead that came from a list the business chose, not from a signal
OWN = "list_own_copy"  # and of one whose emails the list holds, written for that person (`own_copy`)
# What such emails may be. Every other sequence is 3 emails, bodies up to 700.
OWN_STEPS, OWN_BODY_MAX = (2, 3, 4, 5), 1000
SENIORITY = {"vp": 0, "director": 1, "manager": 2}
COUNTS = ("invalid_signal", "stale", "superseded", "unknown_account", "merged", "suppressed", "below_threshold",
          "not_enriched", "bad_enrichment", "recently_touched", "no_contact", "crowded", "qualified")  # fmt: skip

# Each first email has five parts, in this order: what was seen, the problem that comes with it, what we do about it, a
# case or study with its figure and source, and a question with an ask for 15 to 20 minutes (docs/email.md). The problem
# is told in the reader's terms: pipeline and reps for a sales leader, revenue for whoever runs the company.
# shortcut: nobody is greeted by name, since the warehouse holds no names; add it when it does. The cases are other
# companies' results, named as theirs; use a customer's own once there is one.
RUNS_IT = re.compile(r"^(?!.*\bassistant\b).*\b(?:ceo|chief executive|(?<!product )(?<!account )(?:co-?)?owner|"
                     r"(?:co-?)?founder|(?:(?<!vice )(?<!vice-)(?<!sales )president|managing (?:director|partner))"
                     r"(?!.*\bsales\b))\b")  # fmt: skip
KEEP = "You keep the CRM you have"
CLEAN = (f"We list the records that look like duplicates or have no owner. {KEEP}, and nothing in it changes until you "
         "approve it.")  # fmt: skip
WHO = "Do you look after the CRM, or does someone else?"
ASK = " I can show you how it works in 15 to 20 minutes."
# https://validity.com/customers/barbri
BARBRI = ("Validity wrote up BARBRI, a legal education company whose salespeople sometimes worked the same prospect "
          "as if it were new. It now merges 6,000 duplicate records a month.")  # fmt: skip
# https://www.gong.io/blog/cold-call-stats
GONG = "Gong found that reps who say why they're calling have a 2.1 times higher success rate on cold calls."
# https://www.hubspot.com/case-studies/how-cyber-advisors-made-sure-no-business-in-crisis-got-ignored-with-hubspots-prospecting-agent
CYBER = ("HubSpot wrote up Cyber Advisors, an IT services company that couldn't see what happened to a new lead. With "
         "HubSpot's AI agent following up on every one, 22% of them replied.")  # fmt: skip

# For each kind of signal: the subject, what was seen, the problem for a sales leader and for whoever runs the company,
# and the rest.
OPENERS = {
    "funding": (
        "{account}: congrats on the round", "I saw {account} raised a new round.",
        "When a sales team grows fast after a raise, two reps often end up calling the same customer, because the CRM "
        "holds that customer twice.",
        "A raise usually comes with a bigger revenue target, and it's hard to see where you stand when the CRM holds "
        "the same customer twice.",
        (CLEAN, BARBRI, WHO + ASK)),
    "hiring": (
        "{account} is hiring", "I saw {account} is hiring.",
        "If any of them are sales reps, they need people to call in their first week, and most get a cold list.",
        "If any of them are sales reps, you pay for every week before their first deal, and most start on a cold list.",
        (f"We give each rep a list of companies with a fresh reason to call written next to the name. {KEEP}.", GONG,
         "Who decides who your new reps call first?" + ASK)),
    "usage": (
        "More activity at {account}", "Your team at {account} has been using our product more lately.",
        "As more people join in, the same customer often goes into the CRM twice, and two reps end up working it.",
        "As more people join in, the same customer often goes into the CRM twice, and it gets harder to trust the "
        "revenue you see there.",
        (CLEAN, BARBRI, WHO + ASK)),
    "onchain": (
        "Onchain activity at {account}", "I saw new onchain activity linked to {account}.",
        "Sales teams often hear about activity like that weeks later, when it's too late to turn into pipeline.",
        "Activity like that is often revenue nobody follows up on, because sales hears about it weeks later.",
        (f"We match it to the company and its owner in your CRM, and the rep gets a list to follow up. {KEEP}.", CYBER,
         "Who follows up on that activity today?" + ASK)),
}  # fmt: skip
FOLLOW_UPS = (
    (3, "Following up: {account}", "Hi, did you get a chance to read my last note? If {account} has this covered, tell "
                                   "me and I'll leave it there."),
    (7, "My last note", "Hi, this is my last note. If you want to look at it later, reply here and I'll pick it up."),
)  # fmt: skip


@dataclass(frozen=True)
class Lead:
    account_id: str
    contact_id: str
    role: str | None
    owner_id: str | None
    owner_source: str  # "crm" | "round_robin" | "unassigned"
    score: int
    signal_id: str
    signal_kind: str
    steps: tuple[dict[str, Any], ...]
    test: str | None = None  # the named test it is in, and which version it gets (`own_copy`)
    version: str | None = None
    wording_ok: tuple[str, ...] = ()  # phrases its writer keeps, so the send doesn't hold them (`humanizer`)


@dataclass(frozen=True)
class Result:
    leads: tuple[Lead, ...]
    stale: tuple[str, ...]
    counts: Mapping[str, int]
    checks: tuple[dq.CheckResult, ...]  # (freshness over all valid signals, null rate over lookups)
    lookups: int
    warnings: tuple[str, ...] = ()  # stale contacts and crowded companies, by id (see `lists`)


@dataclass(frozen=True)
class Synced:
    written: int
    refused: int


class MockCRM:
    """Stands in for a CRM behind the one call a real one would get."""

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def enroll_sequence(self, action: guard.Action, body: Mapping[str, Any]) -> bool:
        # shortcut: an in-process mock with no idempotency key, so an approved retry would enroll twice; when the CRM
        # is a real HTTP API, call it through core.client.Client, which sends an Idempotency-Key, keyed on
        # (account, contact, signal), not on the copy or owner, which can change.
        self.records.append(dict(body))
        return True


def _valid_signal(s: Mapping[str, Any]) -> bool:
    strength = s.get("strength")
    ids_ok = all(isinstance(s.get(k), str) and s.get(k) for k in ("signal_id", "account_id"))
    in_range = isinstance(strength, int | float) and not isinstance(strength, bool) and 0 <= strength <= 1
    return ids_ok and s.get("kind") in sample_data.SIGNAL_KINDS and in_range


def _recent(row: Mapping[str, Any], column: str, max_age: timedelta, now: datetime) -> bool:
    # The shared freshness rule, one row at a time, so this step and the data-quality check can never disagree.
    return dq.freshness([row], column, max_age=max_age, now=now, every_row=True).passed


def score(strength: float, company: Mapping[str, Any]) -> int:
    # half rounds up
    return int(60 * strength + 0.5) + scoring.fit_timing(company["headcount"], company["funding_stage"])


def write_sequence(inp: Mapping[str, Any]) -> dict[str, Any]:
    """Plain replacement, so a template typo such as {acount} stays visible to the copy checks instead of crashing."""
    # shortcut: an account name over about 40 characters can push a subject past 70 and fail copy_shape; trim or
    # use a short name field once real CRM names arrive.
    subject, seen, for_sales, for_owner, rest = OPENERS[inp["kind"]]
    problem = for_owner if RUNS_IT.search(str(inp.get("role") or "").lower()) else for_sales
    first = "\n\n".join(("Hi,", f"{seen} {problem}", *rest))
    return {"steps": list(fill([(0, subject, first), *FOLLOW_UPS], str(inp["account"]), inp.get("role")))}


def fill(emails: Sequence[tuple[int, str, str]], account: str, role: str | None) -> tuple[dict[str, Any], ...]:
    """The steps of a sequence for one company name and job title, from (day, subject, body) templates."""
    title = " ".join(str(role or "").split()) or "a leader there"

    def put(text: str) -> str:
        return text.replace("{account}", account).replace("{role}", title)

    return tuple({"day": day, "subject": put(s), "body": put(b)} for day, s, b in emails)


def _texts(output: Mapping[str, Any]) -> list[str] | None:
    """Every subject and body, or None when the output is malformed."""
    steps = output.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, Mapping) for s in steps):
        return None
    texts = [s.get(k) for s in steps for k in ("subject", "body")]
    return [t for t in texts if isinstance(t, str)] if all(isinstance(t, str) for t in texts) else None


def _result(name: str, ok: bool, detail: str) -> dq.CheckResult:
    return dq.CheckResult(name, ok, float(not ok), 0, detail)


def copy_shape(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
    steps, texts = output.get("steps"), _texts(output)
    sizes, body_max = (OWN_STEPS, OWN_BODY_MAX) if case.input.get("kind") == OWN else ((3,), 700)
    if texts is None or not isinstance(steps, list) or len(steps) not in sizes:
        return _result("copy_shape", False, f"not exactly {' or '.join(map(str, sizes))} well-formed steps")
    days = [s.get("day") for s in steps]
    ok_days = all(isinstance(d, int) for d in days) and days[0] == 0 and all(a < b for a, b in pairwise(days))
    ok_len = all(0 < len(s["subject"]) <= 70 and 0 < len(s["body"]) <= body_max for s in steps)
    return _result("copy_shape", ok_days and ok_len, f"{len(steps)} steps, days in order, lengths in limits"
                   if ok_days and ok_len else "bad days or a subject/body length out of limits")  # fmt: skip


def copy_filled(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
    texts = _texts(output)
    ok = texts is not None and not any("{" in t or "}" in t for t in texts)
    return _result("copy_filled", ok, "no unfilled placeholders" if ok else "unfilled placeholder or malformed")


def copy_personal(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
    texts, name = _texts(output), str(case.input.get("account", ""))
    named = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)" if case.input.get("kind") == OWN else re.escape(name))
    ok = texts is not None and bool(name) and any(named.search(t) for t in texts[:2])
    return _result("copy_personal", ok, "first step names the account" if ok else "first step misses the account")


def copy_safe(output: Mapping[str, Any], case: ev.Case) -> dq.CheckResult:
    texts = _texts(output)
    if texts is not None:  # subject, body, subject, ...: a body may have several lines, a subject never
        texts = [t.replace("\n", " ") if i % 2 else t for i, t in enumerate(texts)]
    ok = texts is not None and not any(
        "@" in t or "http" in t.lower() or any(ord(ch) < 32 or ord(ch) == 127 for ch in t) for t in texts
    )
    return _result("copy_safe", ok, "no addresses, links or control characters" if ok else "unsafe text or malformed")


COPY_CHECKS: tuple[ev.Check, ...] = (copy_shape, copy_filled, copy_personal, copy_safe)


def check_copy(lead: Lead, account_name: str) -> list[dq.CheckResult]:
    case = ev.Case(lead.account_id, {"account": account_name, "kind": lead.signal_kind, "role": lead.role}, {})
    return ev.deterministic({"steps": list(lead.steps)}, case, COPY_CHECKS)


def _pick_contact(contacts: Sequence[Mapping[str, Any]], touched: set[str]) -> Mapping[str, Any] | None:
    free = [c for c in contacts if c["contact_id"] not in touched]
    return min(free, key=lambda c: (SENIORITY.get(c.get("seniority") or "", 3), c["contact_id"]), default=None)


def in_a_deal(opportunities: Sequence[Mapping[str, Any]], accounts: Sequence[Mapping[str, Any]] = ()) -> set[str]:
    """Accounts that are customers or have an open deal: they never get cold outreach. An old CRM holds one company
    several times with the deal on one record, so a deal counts for each of `accounts` with the same website."""
    deals = {o["account_id"] for o in opportunities if o.get("outcome") == "won" or o.get("stage") != "closed"}
    site = {a["account_id"]: base_domain(crm.own_site(a.get("domain"))) for a in accounts}
    sites = {site.get(i) for i in deals} - {None}
    return deals | {i for i, s in site.items() if s in sites}


def build_leads(
    tables: Mapping[str, Sequence[Mapping[str, Any]]],
    enrich: Callable[[guard.Action, str], Mapping[str, Any] | None],
    *,
    now: datetime,
    allow_stale: bool = False,
) -> Result:
    counts = dict.fromkeys(("signals", *COUNTS), 0)
    counts["signals"] = len(tables["signals"])
    valid = []
    for s in tables["signals"]:
        if _valid_signal(s):
            valid.append(s)
        else:
            counts["invalid_signal"] += 1
    stale = sorted(s["signal_id"] for s in valid if not _recent(s, "seen_at", sample_data.STALE_AFTER, now))
    counts["stale"] = len(stale)
    freshness = dq.freshness(valid, "seen_at", max_age=sample_data.STALE_AFTER, now=now, every_row=True)
    best: dict[str, Mapping[str, Any]] = {}
    dropped = set(stale)
    for s in valid:
        if s["signal_id"] in dropped:
            continue
        cur = best.get(s["account_id"])
        if cur is None or (-s["strength"], s["signal_id"]) < (-cur["strength"], cur["signal_id"]):
            best[s["account_id"]] = s
    counts["superseded"] = len(valid) - len(stale) - len(best)

    accounts = {a["account_id"]: a for a in tables["accounts"]}
    suppressed = in_a_deal(tables["opportunities"], tables["accounts"])
    contacts: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for c in tables["contacts"]:
        contacts[c["account_id"]].append(c)
    # An unreadable touch time counts as recent: when in doubt, do not email the contact.
    readable = timedelta(days=36500)  # every readable time passes at this age, so a failure means unreadable
    touched = {t["contact_id"] for t in tables["touches"] if t.get("contact_id")
               and (_recent(t, "at", TOUCH_COOLDOWN, now) or not _recent(t, "at", readable, now))}  # fmt: skip

    lookups: list[dict[str, Any]] = []
    picked: Picked = []
    for account_id in sorted(best):
        sig, acc = best[account_id], accounts.get(account_id)
        if acc is None:
            counts["unknown_account"] += 1
        elif acc.get("merged_into"):
            counts["merged"] += 1
        elif account_id in suppressed:
            counts["suppressed"] += 1
        else:
            domain = str(acc.get("domain", ""))
            action = guard.Action("enrichment", "company_lookup", "GET",
                                  "https://enrich.test/v1/companies?domain=" + quote(domain, safe=""))  # fmt: skip
            # shortcut: an in-process mock with no retry, dead-letter queue or monitoring; when enrichment is a real
            # HTTP API, call it through core.client.Client, which adds all three.
            company = enrich(action, domain)
            good = company is not None and enrichment.valid_company(company)
            lookups.append({"headcount": company["headcount"] if good and company is not None else None})
            if company is None:
                counts["not_enriched"] += 1
            elif not good:
                counts["bad_enrichment"] += 1
            elif (points := score(sig["strength"], company)) < QUALIFY_AT:
                counts["below_threshold"] += 1
            elif not contacts.get(account_id):
                counts["no_contact"] += 1
            elif (contact := _pick_contact(contacts[account_id], touched)) is None:
                # shortcut: enrollments are not saved back as touches, so tomorrow's run picks the same contacts;
                # once CRM writes are approved for real, each enrollment becomes a touch and this cooldown stops it.
                counts["recently_touched"] += 1
            else:
                picked.append((sig, acc, contact, points))

    leads, warnings, counts["crowded"] = _leads(
        picked, tables, now, allow_stale,
        lambda sig, acc, c: write_sequence({"account": acc.get("name", ""), "kind": sig["kind"],
                                            "role": c.get("role")})["steps"])  # fmt: skip
    counts["qualified"] = len(leads)
    null_rate = dq.null_rate(lookups, "headcount", max_rate=0.10)
    return Result(leads, tuple(stale), counts, (freshness, null_rate), len(lookups), warnings)


def list_leads(tables: Mapping[str, Sequence[Mapping[str, Any]]],
               write: Callable[[str, str | None], tuple[dict[str, Any], ...]], *, now: datetime,
               allow_stale: bool = False) -> Result:  # fmt: skip
    """Every contact on a list the business chose, with its own emails (`own_copy`). Nobody is scored and no signal is
    needed: choosing the list was the choice. Customers, open deals and stale contacts are treated as in
    `build_leads`. A company with many people stays whole: the daily limit per company spreads it over days."""
    counts = dict.fromkeys(("signals", *COUNTS), 0)
    counts["signals"] = len(tables["contacts"])
    accounts = {a["account_id"]: a for a in tables["accounts"]}
    deals = in_a_deal(tables["opportunities"], tables["accounts"])
    picked: Picked = []
    for c in tables["contacts"]:
        acc = accounts.get(c["account_id"])
        if acc is None:
            counts["unknown_account"] += 1
        elif c["account_id"] in deals:
            counts["suppressed"] += 1
        else:
            picked.append(({"signal_id": LIST, "kind": LIST}, acc, c, 0))
    leads, warnings, _ = _leads(picked, tables, now, allow_stale,
                                lambda _, acc, c: write(acc["name"], c.get("role")), share=False)  # fmt: skip
    counts["qualified"] = len(leads)
    return Result(leads, (), counts, (), 0, warnings)


Picked = list[tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any], int]]


def _leads(picked: Picked, tables: Mapping[str, Sequence[Mapping[str, Any]]], now: datetime, allow_stale: bool,
           write: Callable[[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]], Sequence[dict[str, Any]]],
           *, share: bool = True) -> tuple[tuple[Lead, ...], tuple[str, ...], int]:  # fmt: skip
    """The picked contacts as leads, the warnings about them, and how many a crowded company lost (`share` limits a
    company's share of the list)."""
    # shortcut: round robin ignores rep load and territory, and an unowned account can get a different rep another
    # day; route by territory and capacity, and save the owner, once those exist.
    # Before any lead is made: a stale contact refuses the list (lists.StaleList), and a crowded company keeps only
    # its best-scored leads.
    fresh = lists.check_staleness([c for _, _, c, _ in picked], now=now, allow_stale=allow_stale)
    warnings = [f"contact {i} verified more than {lists.WARN_DAYS} days ago" for i in fresh.warned]
    warnings += [f"contact {i} not verified in {lists.REFUSE_DAYS} days, sent by override" for i in fresh.stale]
    picked, crowded = _uncrowd(picked, warnings) if share else (picked, 0)
    reps = sorted({a["owner_id"] for a in tables["accounts"] if a.get("owner_id") and not a.get("merged_into")})
    leads, turn = [], 0
    for sig, acc, contact, points in picked:
        owner, source = acc.get("owner_id") or None, "crm"
        if owner is None:
            owner, source = (reps[turn % len(reps)], "round_robin") if reps else (None, "unassigned")
            turn += 1
        leads.append(Lead(acc["account_id"], contact["contact_id"], contact.get("role"), owner, source, points,
                          sig["signal_id"], sig["kind"], tuple(write(sig, acc, contact))))  # fmt: skip
    return tuple(leads), tuple(warnings), crowded


def _uncrowd(picked: Picked, warnings: list[str]) -> tuple[Picked, int]:
    """Drop the lowest-scored leads at any company over the limit; warn for each company over the warning share."""
    domains = [str(acc.get("domain") or "") for _, acc, _, _ in picked]
    crowd = lists.check_domain_concentration(domains)
    company = [base_domain(d.strip().lower()) for d in domains]
    for name in crowd.warned:
        ids = sorted(str(acc["account_id"]) for (_, acc, _, _), b in zip(picked, company, strict=True) if b == name)
        warnings.append(f"accounts {', '.join(ids)}: one company, over {lists.WARN_PCT}% of the list")
    drop: set[int] = set()
    for name in crowd.over:
        at = sorted((n for n, b in enumerate(company) if b == name),
                    key=lambda n: (-picked[n][3], str(picked[n][1]["account_id"])))  # fmt: skip
        drop |= set(at[crowd.cap:])
    return [p for n, p in enumerate(picked) if n not in drop], len(drop)


def sync(leads: Sequence[Lead], enroll: Callable[[guard.Action, Mapping[str, Any]], bool]) -> Synced:
    """One guarded write per lead. A refusal (no person's yes) is counted and the run goes on."""
    written = refused = 0
    for lead in leads:
        action = guard.Action("crm", "enroll_sequence", "POST",
                              f"https://crm.test/v1/accounts/{quote(lead.account_id, safe='')}/sequence-enrollments",
                              ("account_id", "contact_id", "owner_id", "steps"))  # fmt: skip
        body = {"account_id": lead.account_id, "contact_id": lead.contact_id, "owner_id": lead.owner_id,
                "steps": [dict(s) for s in lead.steps]}  # fmt: skip
        try:
            written += bool(enroll(action, body))
        except guard.GuardRefused:
            refused += 1
    return Synced(written, refused)


def plan(result: Result, synced: Synced) -> dict[str, Any]:
    """Ids, scores and template copy only: no email hashes, domains or enrichment fields. Never `applied` here."""
    return {"leads": [asdict(lead) for lead in result.leads], "counts": dict(result.counts),
            "crm_sync": asdict(synced), "applied": False}  # fmt: skip
