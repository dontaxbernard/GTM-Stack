"""Random made-up CRMs for the missed revenue list, each checked against an answer worked out another way.

One run is one CRM from one seed: up to 8 companies (some listed twice, some that only look alike, some merged) with
their deals, contacts and leads. The records are written the way HubSpot, Salesforce or a CSV export gives them, read by
the real connector, listed by `revenue.find`, and compared with `expect`, which works from what was planted and never
looks at the module. With `--full` the run also goes through the database and the command, twice.

    python -m tests.revenue.stress --runs 1000000 --workers 4 --start 0
"""

from __future__ import annotations

import argparse
import csv
import functools
import hashlib
import json
import multiprocessing
import random
import re
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from gtm_stack import core as guard
from gtm_stack import crm, revenue
from gtm_stack.cli import missed_revenue
from gtm_stack.core import client
from gtm_stack.crm import csv_files, hubspot, person_ids, salesforce
from gtm_stack.data import warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.revenue import listed

squash = csv_files.squash
NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
CRMS = ("hubspot", "salesforce", "csv")
BAD_DATE = "around easter"
SF = "https://acme-dev.my.salesforce.com"
# What people type, by what it means for a call. Written before looking at the module's word lists.
LOST_FOR_GOOD = ("Unqualified", "Not a fit", "Not qualified", "Bad fit", "Out of business", "Duplicate deal",
                 "Asked us to stop calling", "Do not contact", "Company closed down", "No longer in business", "Spam",
                 "They went bankrupt", "Never a real opportunity - test deal", "Wrong number", "Not interested",
                 "Unsubscribed", "Don't call again", "Poor fit for the product", "No need for it",
                 "Ceased trading")  # fmt: skip
WORTH_A_TRY = ("Price", "No budget this year", "Chose another vendor", "Went with a competitor, better fit for them",
               "Timing", "Not a priority right now", "Champion left the company", "No decision", "Never called back",
               "Missing a feature", "Too expensive", "Contract with someone else until spring", "Went dark",
               "Project on hold", "Legal took too long", "No response", "Budget frozen", "Need sign-off from the board",
               "They stopped answering our calls", "Not the right time", None, None)  # fmt: skip
WAITING = ("New", "Open", "Open - Not Contacted", "NEW", "Not yet contacted", "To be contacted", "Never contacted",
           "Hot", "Qualified", "Uncontacted", None, None, None)  # fmt: skip
WORKED = ("Attempted to contact", "ATTEMPTED_TO_CONTACT", "Connected", "In progress", "IN_PROGRESS", "OPEN_DEAL",
          "BAD_TIMING", "Working - Contacted", "Nurturing", "Closed - Converted", "Closed - Not Converted",
          "Meeting booked", "Contacted", "Left voicemail", "Called twice")  # fmt: skip
RULED_OUT = ("Unqualified", "UNQUALIFIED", "Junk", "Bad data", "Not a fit", "Do not call", "Duplicate", "Disqualified",
             "Competitor", "Student", "Wrong person")  # fmt: skip
EDGES = (0, 1, 2, 3, 29, 30, 31, 89, 90, 91, 539, 540, 541)


@dataclass
class Company:
    ids: list[str]
    name: str
    site: str
    test: bool = False
    talked: datetime | None = None
    twin: Company | None = None  # it may be the same one, only a person can say
    merged: bool = False  # its second record was merged by a person and shares no name or site


@dataclass
class Deal:
    id: str
    company: Company | None
    record: str | None  # which of the company's records it is on
    outcome: str | None
    amount: int | None
    created: datetime | None
    closed: datetime | None  # the expected day, while it is open
    last: datetime | str | None
    next: datetime | str | None
    task: bool
    overdue: bool
    reason: str | None
    final: bool  # the reason rules out a call
    currency: str | None
    stage: str


@dataclass
class Person:
    id: str
    email: str | None
    phone: str | None
    page: str | None = None  # LinkedIn, which only a file gives
    company: Company | None = None
    record: str | None = None
    says: str | None = None  # the company name a Salesforce lead gives
    created: datetime | None = None
    last: datetime | str | None = None
    next: datetime | str | None = None
    status: str | None = None
    kind: str = "waiting"  # what the status means
    moved: bool = False
    no_calls: bool = False
    no_mail: bool = False
    contact: bool = False  # a Salesforce contact, not a lead
    asked_off: str = ""  # how they asked: by which of email, phone or page they are known
    we_wrote: datetime | None = None


@dataclass
class World:
    crm: str
    companies: list[Company] = field(default_factory=list)
    deals: list[Deal] = field(default_factory=list)
    people: list[Person] = field(default_factory=list)
    rules: revenue.Rules = field(default_factory=revenue.Rules)
    dates: str = "%Y-%m-%d %H:%M:%S"  # how a file writes them


def vary(r: random.Random, text: str | None) -> str | None:
    """The same words as someone else would type them."""
    if text is None:
        return r.choice((None, "", "  "))
    how = r.randrange(8)
    if how == 0:
        return text.upper()
    if how == 1:
        return text.lower()
    if how == 2:
        return f"  {text}. "
    if how == 3:
        return text.replace("'", "\u2019").replace(" ", "\u00a0")
    if how == 4:
        return text.replace(" ", "_")
    if how == 5:
        return f"{text} ({r.choice(('per Sam', 'see notes', 'Q3', 'call 7/14'))})"
    return text


def world(seed: int) -> World:
    r = random.Random(seed)  # nosec B311: test data
    w = World(CRMS[seed % 3])
    if r.random() < 0.3:
        w.rules = revenue.Rules(r.choice((1, 14, 30, 45, 90)), r.choice((30, 60, 180)), r.choice((1, 7, 30)),
                                r.choice((200, 365, 730)))  # fmt: skip
    edges = [*EDGES, *(n + x for n in (w.rules.quiet, w.rules.lost_after, w.rules.lead_after, w.rules.oldest)
                       for x in (-1, 0, 1))]  # fmt: skip
    if w.crm == "csv" and r.random() < 0.4:
        w.dates = r.choice(("%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%Y-%m-%dT%H:%M:%SZ"))
    coarse = w.crm == "salesforce" or (w.crm == "csv" and r.random() < 0.5)  # activity dates with no time of day

    def when(*, day: bool = False, ahead: bool = True) -> datetime:
        days = r.choice(edges) if r.random() < 0.45 else r.randrange(0, 900)
        t = NOW - timedelta(days=days, seconds=r.choice((-1, 0, 0, 1, r.randrange(86_400))))
        if ahead and r.random() < 0.06:
            t = NOW + timedelta(days=r.randrange(1, 60))
        t = t if w.dates.count("%S") else t.replace(second=0)
        return t.replace(hour=0, minute=0, second=0) if day else t

    def maybe(chance: float, **kw: Any) -> datetime | None:
        return when(**kw) if r.random() < chance else None

    logged = r.random() < 0.8  # some businesses never log or export activity

    def touch(chance: float) -> datetime | str | None:
        if not logged:
            return None
        return BAD_DATE if r.random() < 0.03 else maybe(chance, day=coarse)

    letters = "bcdfglmnprstvz"
    serial = 0

    def fresh() -> tuple[str, str]:
        nonlocal serial
        serial += 1
        word = "".join(r.choice(letters) + r.choice("aeiou") for _ in range(4)) + chr(96 + serial)
        return word.title() + " " + r.choice(("Labs", "Freight", "Foods", "Partners")), word

    def add(name: str, site: str, **kw: Any) -> Company:
        talked = touch(0.4)
        c = Company([f"{100 + len(w.companies) * 10}"], name, site,
                    talked=talked if isinstance(talked, datetime) else None, **kw)  # fmt: skip
        w.companies.append(c)
        return c

    for _ in range(r.randrange(0, 6)):
        name, word = fresh()
        roll = r.random()
        if roll < 0.06:
            add(f"Test Company {serial}", f"{word}.example", test=True)
            continue
        c = add(name, f"{word}.example")
        if roll < 0.2:
            c.ids.append(str(int(c.ids[0]) + 1))  # the same company, listed twice
        elif roll < 0.26 and w.crm != "csv":
            c.ids.append(str(int(c.ids[0]) + 1))
            c.merged = True
        elif roll < 0.4:
            other = add(name if r.random() < 0.7 else fresh()[0], f"{word}.test" if r.random() < 0.6 else "", twin=c)
            if other.name != name:
                other.site = c.site  # a second name on one website
            c.twin = other
    pools: tuple[Company | None, ...] = (*w.companies, *w.companies, None)
    coin = r.choice((None, "USD", "usd", "EUR"))
    for n in range(r.randrange(0, 9) if r.random() < 0.95 else 30):
        at = r.choice(pools)
        outcome = r.choice((None, None, "lost", "lost", "won"))
        created: datetime | None = when(ahead=r.random() < 0.3)
        if r.random() < 0.05:
            created = NOW - timedelta(days=r.randrange(900, 14_000))
        if w.crm == "csv" and r.random() < 0.1:
            created = None
        closed = maybe(0.95, day=w.crm == "salesforce")
        final = outcome == "lost" and r.random() < 0.3
        reason = vary(r, r.choice(LOST_FOR_GOOD if final else WORTH_A_TRY)) if outcome == "lost" else None
        if w.crm == "salesforce":  # it has no standard field for it
            reason, final = None, False
        amount = r.choice((None, 0, -500, *(r.randrange(100, 90_000) for _ in range(12))))
        if r.random() < 0.01:
            amount = 90_000_000
        w.deals.append(Deal(
            f"{500 + n}", at, r.choice(at.ids) if at else None if w.crm == "csv" else r.choice((None, "9")), outcome, amount, created, closed,
            touch(0.6), None if w.crm == "salesforce" else BAD_DATE if r.random() < 0.02 else maybe(0.1),
            w.crm == "salesforce" and r.random() < 0.15, r.random() < 0.3, reason, final,
            (r.choice(("USD", "EUR", "GBP")) if r.random() < 0.1 else coin) if w.crm != "salesforce" else None,
            r.choice(("Discovery", "Proposal", "Contract sent"))))  # fmt: skip
        if n and r.random() < 0.04:  # the same deal entered twice
            a, b = w.deals[-2:]
            b.company, b.record, b.amount, b.stage, b.outcome, b.created = (a.company, a.record, a.amount, a.stage,
                                                                            a.outcome, a.created)  # fmt: skip
            b.reason, b.final = a.reason, a.final
    quiet_world = r.random() < 0.15  # nobody in it was ever followed up with
    for n in range(r.randrange(0, 9)):
        at = r.choice(pools)
        p = Person(f"{700 + n}", f"p{n}@{at.site if at and at.site else f'home{n}.example'}",
                   None if r.random() < 0.4 else f"+1 415 555 01{n:02d}",
                   f"person-{n}" if w.crm == "csv" and r.random() < 0.3 else None, at, r.choice(at.ids) if at else None)
        if p.phone and r.random() < 0.3:
            p.email = None
        p.created = when(ahead=r.random() < 0.3)
        p.last = None if quiet_world else touch(0.25)
        p.next = maybe(0.05) if w.crm != "salesforce" else None
        p.kind = r.choice(("waiting",) * 5 + ("worked", "out"))
        p.status = vary(r, r.choice({"waiting": WAITING, "worked": WORKED, "out": RULED_OUT}[p.kind]))
        p.moved, p.no_calls, p.no_mail = (r.random() < chance for chance in (0.1, 0.05, 0.05))
        p.asked_off = r.choice(("email", "phone", "page")) if r.random() < 0.12 else ""
        p.we_wrote = maybe(0.08, ahead=False)
        if w.crm == "salesforce":
            p.contact = r.random() < 0.3
            if not p.contact:
                p.says = p.company.name if p.company else r.choice((None, "Test Company", "Aspen Works", "aspen works, inc."))
                p.company = p.record = None
        if n and r.random() < 0.1:  # one person, two records
            q = w.people[-1]
            p.email, p.phone, p.page, p.asked_off, p.we_wrote = q.email, q.phone, q.page, q.asked_off, q.we_wrote
            if w.crm == "csv" and not (p.company and q.company):  # a file links the copy too, by the address
                p.company, p.record = q.company, q.record
            p.email = p.email and r.choice((p.email, p.email.upper(), f" {p.email.title()} "))
            end = number(p)
            p.phone = p.phone and r.choice((p.phone, f"(415) 555-{end}", f"1.415.555.{end} ext 7"))
        w.people.append(p)
    return w


# --- What the list should say, from what was planted ----------------------------------------------------------------


def address(p: Person) -> str:
    return (p.email or "").strip().lower()


def number(p: Person) -> str:
    found = re.search(r"555.(\d{4})", p.phone or "")
    return found[1] if found else ""


def expect(w: World) -> tuple[dict[tuple[str, str], tuple[Any, ...]], Counter[str]]:
    """((kind, id) -> (ready?, amount, currency, whose), how many records of each kind there are)."""
    day = timedelta(days=1)
    known = [c for c in w.companies]
    twins = {id(c): c.twin for c in known}
    twins |= {id(c.twin): c for c in known if c.twin}
    leads = [p for p in w.people if not p.contact and p.created and (p.email or p.phone)]
    everyone = [p for p in w.people if p.email or (p in leads)]

    def same(a: Person, b: Person) -> bool:
        if a.email and b.email:
            return address(a) == address(b)
        return number(a) == number(b) != ""

    def off(p: Person) -> bool:
        return bool({"email": p.email, "phone": p.phone and not p.contact, "page": p.page, "": ""}[p.asked_off])

    def moments(c: Company, but: Deal | None = None) -> list[datetime]:
        found = [c.talked, *(d.last for d in w.deals if d.company is c and d is not but)]
        found += [t for p in everyone if p.company is c for t in (p.last if not p.contact else None,
                                                                  p.we_wrote if p.email else None)]  # fmt: skip
        return [t for t in found if isinstance(t, datetime)]

    def left_alone(c: Company | None) -> bool:
        there = [p for p in everyone if c is not None and p.company is c]
        return bool(there) and all(any(off(q) for q in there if q is p or (q.email and address(q) == address(p))) for p in there)

    def alive(c: Company | None) -> bool:
        return c is not None and any(d.company is c and d.outcome != "lost" for d in w.deals)

    prices = sorted(d.amount for d in w.deals if d.amount and d.amount > 0)
    middle = (prices[(len(prices) - 1) // 2] + prices[len(prices) // 2]) / 2 if len(prices) >= 20 else None
    odd = set()
    for i, d in enumerate(w.deals):
        shut = d.closed if d.outcome else None
        twice = d.amount and d.created and any(
            (e.record if e.company else None, e.company, e.amount, e.stage, e.outcome) ==
            (d.record if d.company else None, d.company, d.amount, d.stage, d.outcome) and e.created
            and e.created.date() == d.created.date() for e in w.deals[:i] if (e.record == d.record))  # fmt: skip
        if ((d.amount or 0) < 0 or twice or (middle and (d.amount or 0) > 500 * middle)
                or (d.created and shut and shut.date() < d.created.date())
                or any(t and t.year < 1990 for t in (d.created, shut))
                or any(t and t.date() > (NOW + day).date() for t in (d.created, shut))
                or (not d.outcome and d.created and d.created.date() < (NOW - 3 * 365 * day).date())):  # fmt: skip
            odd.add(d.id)
    out: dict[tuple[str, str], tuple[Any, ...]] = {}
    anything = any(d.last for d in w.deals)

    def put(kind: str, d: Deal, doubt: bool) -> None:
        worth = d.amount if (d.amount or 0) > 0 else None
        out[kind, d.id] = (not doubt, worth, (d.currency or "").upper(), d.company.name if d.company else "")

    for d in w.deals:
        if d.outcome is not None:
            continue
        last = d.last if isinstance(d.last, datetime) else None
        stamps = [t for t in (last, d.created) if t]
        newest = max(stamps, default=None)
        ahead = d.next if isinstance(d.next, datetime) else None
        busy = (d.task and not d.overdue) or any(t and t > NOW for t in (last, ahead, d.created))
        if (d.company and d.company.test) or busy or (
                newest and not w.rules.quiet * day <= NOW - newest <= w.rules.oldest * day):
            continue
        if left_alone(d.company):
            continue
        late = d.closed is not None and NOW - d.closed >= w.rules.quiet * day
        around = d.company is not None and any(NOW - t < w.rules.quiet * day for t in moments(d.company, but=d))
        won = [e for e in w.deals if e.outcome == "won" and e.company is d.company and d.company]
        since = any(e.closed is None or d.created is None or e.closed > d.created for e in won)
        silent = not late and (newest is None or (d.last is None and not anything))
        put("quiet", d, d.id in odd or BAD_DATE in (d.last, d.next) or silent or around or since)
    for d in w.deals:
        if d.outcome != "lost":
            continue
        family = [e for e in w.deals if d.company and e.company is d.company]
        later = [e for e in family if e.outcome == "lost" and e is not d and
                 ((e.closed is not None, e.closed or NOW, e.id) > (d.closed is not None, d.closed or NOW, d.id))]  # fmt: skip
        bought = any(e.outcome == "won" and (e.closed is None or d.closed is None or e.closed >= d.closed)
                     for e in family)  # fmt: skip
        last = d.last if isinstance(d.last, datetime) else None
        ahead = d.next if isinstance(d.next, datetime) else None
        if (later or d.final or bought or (d.task and not d.overdue) or (d.company and d.company.test) or left_alone(d.company)
                or any(e.outcome is None for e in family)
                or (d.closed and not w.rules.lost_after * day <= NOW - d.closed <= w.rules.oldest * day)
                or any(t and NOW - t < w.rules.quiet * day for t in (last, ahead))):  # fmt: skip
            continue
        around = d.company is not None and any(NOW - t < w.rules.quiet * day for t in moments(d.company))
        put("lost", d, d.id in odd or BAD_DATE in (d.last, d.next) or d.closed is None or around
            or (d.company is not None and alive(twins.get(id(d.company)))))  # fmt: skip

    def busy_person(p: Person) -> bool:
        phone, mail = p.phone and not p.no_calls, p.email and not p.no_mail
        return bool(p.moved or p.last or (p.we_wrote and p.email) or p.next == BAD_DATE or (isinstance(p.next, datetime) and p.next > NOW) or p.kind != "waiting"
                    or not (phone or mail) or off(p))  # fmt: skip

    def homes(p: Person) -> list[Company]:
        found = [q.company for q in w.people if q.company and q.email and p.email and address(q) == address(p)]
        return ([p.company] if p.company else []) + sorted(found, key=lambda c: c.ids[0])

    def called(name: str) -> str:
        return re.sub(r"\W+", " ", name.lower()).replace(" inc", "").strip()

    waiting: list[tuple[Person, Company | None, str]] = []
    for p in sorted(leads, key=lambda p: (p.created, p.id), reverse=True):
        at, name = homes(p), p.says or (p.company.name if p.company else "")
        kin = [q for q in leads if same(p, q)]
        if (busy_person(p) or any(busy_person(q) for q in kin) or any(d.company in at for d in w.deals)
                or name.startswith("Test Company") or not w.rules.lead_after * day <= NOW - p.created <= w.rules.oldest * day):  # type: ignore[operator]
            continue
        home = at[0] if at else None
        if any(same(p, q) or (home and h is home) or (not home and not h and name and called(name) == called(n))
               for q, h, n in waiting):  # fmt: skip
            if not any(same(p, q) for q, _, _ in waiting):
                waiting.append((p, home, name))
            continue
        waiting.append((p, home, name))
        alike = [c for c in known if name and called(c.name) == called(name) and c not in at]
        alike += [t for c in at if (t := twins.get(id(c))) and t not in at]
        around = any(t >= p.created for c in at for t in moments(c))  # type: ignore[operator]
        doubt = any(alive(c) for c in alike) or not any(q.last for q in leads) or around
        out["new_lead", p.id] = (not doubt, None, "", name)
    return out, Counter({"quiet": sum(d.outcome is None for d in w.deals),
                         "lost": sum(d.outcome == "lost" for d in w.deals), "new_lead": len(leads)})  # fmt: skip


# --- The same CRM as each system gives it ---------------------------------------------------------------------------


def iso(t: datetime | str | None, *, day: bool = False) -> str | None:
    if t is None or isinstance(t, str):
        return t
    return t.strftime("%Y-%m-%d" if day else "%Y-%m-%dT%H:%M:%S.000Z")


def rows_of(w: World) -> list[tuple[Company, str, str, str]]:
    """Each company record: (company, id, name, site)."""
    out = []
    for c in w.companies:
        for i, rid in enumerate(c.ids):
            name, site = (c.name, c.site) if not i else (f"Old {c.name} {rid}", "") if c.merged else (
                f"{c.name.upper()}, Inc.", f"www.{c.site}")  # fmt: skip
            out.append((c, rid, name, site))
    return out


class Fake:
    def __init__(self, pages: dict[str, list[dict[str, Any]]]) -> None:
        self.pages = pages

    def send(self, request: client.Request, timeout: float) -> client.Response:
        parts = urlsplit(request.url)
        if parts.path.startswith("/crm/"):
            body: dict[str, Any] = {"results": self.pages[parts.path.rsplit("/", 1)[1]]}
        else:
            found = self.pages[parse_qs(parts.query)["q"][0].rsplit("FROM ", 1)[1]]
            body = {"totalSize": len(found), "done": True, "records": found}
        return client.Response(200, {}, json.dumps(body).encode())


def hubspot_pages(w: World) -> dict[str, list[dict[str, Any]]]:
    return {
        "companies": [{"id": rid, "properties": {"name": name, "domain": site, "notes_last_updated": iso(c.talked)}}
                      for c, rid, name, site in rows_of(w)],
        "contacts": [{"id": p.id, "properties": {
            "email": p.email, "phone": p.phone, "associatedcompanyid": p.record, "createdate": iso(p.created),
            "notes_last_contacted": iso(p.last), "notes_next_activity_date": iso(p.next), "hs_lead_status": p.status,
            "lifecyclestage": "customer" if p.moved else "lead", "hs_email_optout": "true" if p.no_mail else None,
            "donotcall": "Yes" if p.no_calls else ""}} for p in w.people],
        "deals": [{"id": d.id, "properties": {
            "dealstage": d.stage, "amount": None if d.amount is None else str(d.amount), "createdate": iso(d.created),
            "closedate": iso(d.closed), "hs_is_closed": str(bool(d.outcome)).lower(),
            "hs_is_closed_won": str(d.outcome == "won").lower(), "closed_lost_reason": d.reason,
            "notes_last_updated": iso(d.last), "notes_next_activity_date": iso(d.next),
            "deal_currency_code": d.currency},
            "associations": {"companies": {"results": [{"id": d.record, "type": "deal_to_company"}]}} if d.record else {}}
            for d in w.deals],
    }  # fmt: skip


def salesforce_pages(w: World) -> dict[str, list[dict[str, Any]]]:
    return {
        "Account": [{"Id": rid, "Name": name, "Website": site, "LastActivityDate": iso(c.talked, day=True)}
                    for c, rid, name, site in rows_of(w)],
        "Contact": [{"Id": p.id, "AccountId": p.record, "Email": p.email} for p in w.people if p.contact],
        "Opportunity": [{"Id": d.id, "AccountId": d.record, "StageName": d.stage, "Amount": d.amount,
                         "CreatedDate": iso(d.created), "CloseDate": iso(d.closed, day=True),
                         "IsClosed": bool(d.outcome), "IsWon": d.outcome == "won",
                         "LastActivityDate": iso(d.last, day=True), "HasOpenActivity": d.task, "HasOverdueTask": d.overdue}
                        for d in w.deals],
        "Lead": [{"Id": p.id, "Company": p.says, "Email": p.email, "MobilePhone": p.phone, "CreatedDate": iso(p.created),
                  "Status": p.status, "IsConverted": p.moved, "DoNotCall": p.no_calls, "HasOptedOutOfEmail": p.no_mail,
                  "LastActivityDate": iso(p.last, day=True)} for p in w.people if not p.contact],
    }  # fmt: skip


def write_csv(w: World, folder: Path) -> list[Path]:
    def stamp(t: datetime | str | None) -> str:
        return t.strftime(w.dates) if isinstance(t, datetime) else t or ""

    sheets = {
        "companies": [["Record ID", "Company name", "Company Domain Name", "Last Activity Date"],
                      *([rid, name, site, stamp(c.talked)] for c, rid, name, site in rows_of(w))],
        "contacts": [["Record ID - Contact", "Email", "Mobile Phone", "Associated Company IDs", "Create Date",
                      "Last Activity Date", "Next Activity Date", "Lead Status", "Lifecycle Stage", "Do Not Call",
                      "Unsubscribed from all email", "LinkedIn"],
                     *([p.id, p.email or "", p.phone or "", p.record or "", stamp(p.created), stamp(p.last),
                        stamp(p.next), p.status or "", "Customer" if p.moved else "Lead", "Yes" if p.no_calls else "",
                        "true" if p.no_mail else "", f"https://www.linkedin.com/in/{p.page}/" if p.page else ""] for p in w.people)],
        "deals": [["Record ID - Deal", "Deal Stage", "Amount", "Currency", "Create Date", "Close Date", "Is Closed",
                   "Is Closed Won", "Closed Lost Reason", "Last Activity Date", "Next Activity Date",
                   "Associated Company IDs"],
                  *([d.id, d.stage, "" if d.amount is None else str(d.amount), d.currency or "", stamp(d.created),
                     stamp(d.closed), str(bool(d.outcome)).lower(), str(d.outcome == "won").lower(), d.reason or "",
                     stamp(d.last), stamp(d.next), d.record or ""] for d in w.deals)],
    }  # fmt: skip
    out = []
    for name, sheet in sheets.items():
        if len(sheet) > 1:
            out.append(folder / f"{name}.csv")
            with out[-1].open("w", newline="", encoding="utf-8") as f:
                csv.writer(f).writerows(sheet)
    return out


def read(w: World, folder: Path) -> crm.Import | None:
    how: dict[str, Any] = {"audit": guard.ListAudit(), "monitor": client.Monitor()}
    if w.crm == "hubspot":
        mapping = crm.fieldmap.parse({"hubspot": {"fields": {"do_not_call": ["donotcall"]}}}, "hubspot")
        return hubspot.pull("t", transport=Fake(hubspot_pages(w)), mapping=mapping, **how)
    if w.crm == "salesforce":
        return salesforce.pull(SF, "t", transport=Fake(salesforce_pages(w)), **how)
    for old in folder.glob("*.csv"):
        old.unlink()
    paths = write_csv(w, folder)
    return csv_files.pull(paths, dates="mdy")[0] if paths else None


def check(w: World, folder: Path, full: bool = False) -> list[str]:
    """What is wrong with this CRM's list; empty when it is right."""
    imp = read(w, folder)
    if imp is None:
        return []
    tables = {t: imp.tables[t] for t in ("accounts", "contacts", "opportunities", "leads")}
    merged = {f"{w.crm}:{c.ids[1]}": f"{w.crm}:{c.ids[0]}" for c in w.companies if c.merged}
    for a in tables["accounts"]:
        a["merged_into"] = merged.get(a["account_id"])
    ids = {f"{w.crm}:{i}": i for i in [d.id for d in w.deals] + [p.id for p in w.people]}
    contacted = {email_hash(p.email): iso(p.we_wrote, day=False).replace(".000Z", "Z")  # type: ignore[union-attr]
                 for p in w.people if p.email and p.we_wrote}  # fmt: skip
    stopped = {email_hash(p.email) for p in w.people if p.asked_off == "email" and p.email}
    stopped |= {person_ids.digest(("phone", k)) for p in w.people if p.asked_off == "phone"
                for k in person_ids.phone_keys(p.phone or "")}  # fmt: skip
    stopped |= {person_ids.digest(("linkedin", p.page)) for p in w.people if p.asked_off == "page" and p.page}
    found = revenue.find(tables, now=NOW, rules=w.rules, contacted=contacted, stopped=stopped)
    want, total = expect(w)
    got = {(x.kind, ids[x.record_id]): (not x.check, x.amount, x.currency if x.amount else "", x.company)
           for x in found.rows}  # fmt: skip
    want = {k: (v[0], v[1], v[2] if v[1] else "", v[3]) for k, v in want.items()}
    wrong = [f"{k}: listed {got.get(k)}, expected {want.get(k)}" for k in sorted({*want, *got})
             if (want.get(k) or ())[:3] != (got.get(k) or ())[:3]
             or not named((want.get(k) or ("",))[-1], (got.get(k) or ("",))[-1])]  # fmt: skip
    seen: Counter[str] = Counter(x.kind for x in found.rows)
    for (kind, _), n in found.left_out.items():
        seen[kind] += n
    wrong += [f"{k}: {seen[k]} accounted for of {total[k]}" for k in revenue.KINDS if seen[k] != total[k]]
    if len(got) != len(found.rows):
        wrong.append("a record is on the list twice")
    wrong += order(found)
    again = revenue.find({t: rows[::-1] for t, rows in tables.items()}, now=NOW, rules=w.rules,
                         contacted=contacted, stopped=stopped)  # fmt: skip
    if not any("same company, amount" in c for x in (*found.rows, *again.rows) for c in x.check) \
            and again.rows != found.rows:
        wrong.append("the order the records came in changes the list")
    if full:
        wrong += command(w, imp, found, contacted, stopped, folder)
    return wrong


def named(want: str, got: str) -> bool:
    return want == got or got.lower().startswith(want.lower()) or got.startswith("Old " + want)


def order(found: revenue.Found) -> list[str]:
    out = []
    parts = [[x for x in found.rows if bool(x.check) is late] for late in (False, True)]
    if parts[0] + parts[1] != found.rows:
        out.append("a row to check comes before a ready one")
    for part in parts:
        values = [x.amount for x in part]
        if None in values and any(values[values.index(None):]):
            out.append("a row with no value comes before one with a value")
        for coin in {x.currency for x in part}:
            run = [x.amount for x in part if x.currency == coin and x.amount]
            if run != sorted(run, reverse=True):
                out.append("a smaller deal comes before a larger one")
    for kind in revenue.KINDS:
        if sum(found.value(kind).values()) != sum(x.amount or 0 for x in found.rows if x.kind == kind and not x.check):
            out.append(f"{kind}: the total is not the sum of its rows")
    return out


def command(w: World, imp: crm.Import, found: revenue.Found, contacted: dict[str, str], stopped: set[str],
            folder: Path) -> list[str]:  # fmt: skip
    """The same list out of the database, through the command, twice."""
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        out, said = Path(tmp), list[str]()
        home = out / "crm" / w.crm
        home.mkdir(parents=True)
        conn = warehouse.connect(home / "warehouse.db")
        warehouse.migrate(conn)
        crm.load(conn, imp)
        with conn:
            crm.mark_read(conn, w.crm, NOW)
        conn.close()
        own = warehouse.connect(out / "warehouse.db")
        warehouse.migrate(own)
        with own:
            own.executemany("INSERT INTO outreach_log (tenant, to_sha256, channel, event, day, at, logged_at, test, "
                            "version) VALUES ('acme', ?, 'linkedin', 'messaged', '', ?, ?, '', '')",
                            [(p, at, at) for p, at in contacted.items()])
            own.executemany("INSERT INTO stopped_ids (tenant, kind, id_sha256, at) VALUES ('acme', 'phone', ?, '')",
                            [(s,) for s in sorted(stopped)])  # fmt: skip
        wrong = []
        for turn in (1, 2):
            code = missed_revenue.main(
                ["--tenant", "acme", "--crm", w.crm, "--out", str(out), "--quiet-days", str(w.rules.quiet),
                 "--lost-after-days", str(w.rules.lost_after), "--lead-days", str(w.rules.lead_after), "--oldest-days",
                 str(w.rules.oldest)], env={}, say=said.append, clock=lambda: NOW)  # fmt: skip
            with (home / listed.CALL_LIST).open(encoding="utf-8-sig", newline="") as f:
                rows = list(csv.DictReader(f))
            kept = own.execute("SELECT record_id, kind, amount FROM revenue_listed ORDER BY 1, 2").fetchall()
            ready = sorted((x.record_id, x.kind, x.amount) for x in found.rows if not x.check)
            if code or [(x["Record"], x["Value"]) for x in rows] != [
                    (x.record_id, "" if x.amount is None else str(x.amount)) for x in found.rows]:  # fmt: skip
                wrong.append(f"the command's list differs from the module's (turn {turn})")
            if [tuple(k) for k in kept] != ready:
                wrong.append(f"the record of first listings is wrong (turn {turn})")
        if "  0 listed for the first time" not in said:
            wrong.append("a second run listed a record for the first time again")
        own.close()
        return wrong


def batch(job: tuple[int, int, bool]) -> tuple[int, Counter[str], list[tuple[int, str]], set[bytes]]:
    """Run seeds start..stop: (runs, what they held, the wrong ones, each CRM's fingerprint)."""
    start, stop, full = job
    held: Counter[str] = Counter()
    wrong: list[tuple[int, str]] = []
    prints = set()
    shm = Path("/dev/shm")  # nosec B108: memory, so a million small files don't wear a disk
    csv_files.squash = functools.lru_cache(None)(squash)  # it is pure, and these files share their headers
    with tempfile.TemporaryDirectory(dir=shm if shm.is_dir() else None) as tmp:
        for seed in range(start, stop):
            w = world(seed)
            prints.add(hashlib.blake2b(repr(w).encode(), digest_size=8).digest())
            try:
                bad = check(w, Path(tmp), full)
            except Exception as err:  # a crash is a finding, with its seed
                bad = [f"crash: {type(err).__name__}: {err}"]
            wrong += [(seed, b) for b in bad]
            held.update({w.crm: 1, "deals": len(w.deals), "people": len(w.people), "listed": len(expect(w)[0])})
    return stop - start, held, wrong, prints


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=10_000)
    ap.add_argument("--start", type=int, default=0, help="the first seed; the same seeds give the same CRMs")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--full", action="store_true", help="also through the database and the command")
    args = ap.parse_args(argv)
    began, step = time.monotonic(), max(1, min(2_000, args.runs // args.workers))
    end = args.start + args.runs
    jobs = [(s, min(s + step, end), args.full) for s in range(args.start, end, step)]
    runs, held, wrong, prints = 0, Counter[str](), list[tuple[int, str]](), set[bytes]()
    with multiprocessing.get_context("fork").Pool(args.workers) as pool:
        for n, h, bad, seen in pool.imap_unordered(batch, jobs):
            runs, wrong, prints = runs + n, wrong + bad, prints | seen
            held.update(h)
    print(f"{runs:,} runs ({len(prints):,} different CRMs) in {time.monotonic() - began:.0f}s: {dict(held)}")
    print(f"wrong: {len({s for s, _ in wrong}):,} runs")
    for seed, what in sorted(wrong)[:25]:
        print(f"  seed {seed}: {what}")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
