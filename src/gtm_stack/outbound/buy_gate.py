"""Which leads are real enough to pay for: the check before any paid email or phone lookup.

A paid lookup answers whatever it is asked, so a person who left, or a company matched by its name alone, costs money
and brings back someone else's details. Each lead here must be shown to be a real person, at this company today, in
this job, by proof that was free to collect. The proof is a second file: one row per page or search a person (or an
assistant) looked at, with what it showed.

    buy       the proof holds and there is something to look up
    check     something is missing or two things disagree: a person fixes the lead or its proof, then runs it again
    stop      not to be paid for: they left, asked not to be contacted, are listed twice, or are a test record
    have it   the proof holds and the file already has everything asked for

What counts as proof: one page on the company's own website or the person's own LinkedIn profile, or two different
other sources (a people search and a press page, say), because one database alone is often months out of date. Each
must be at most 30 days old and show the same name, company and job title, still there today. At least one must show the
company's website, since two companies may share a name.

It only reads what is written in the two files: it doesn't open a page or call any service, so a proof row that was
made up passes. Nothing here buys anything.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from gtm_stack import crm
from gtm_stack.crm import csv_files, person_ids
from gtm_stack.email_sending import suppression
from gtm_stack.outbound import names as people
from gtm_stack.quality import dedupe, plausible

BUY, CHECK, STOP, HAVE = "buy", "check", "stop", "have it"
FRESH = timedelta(days=30)  # a page looked at longer ago says little about today
NEW_JOB = timedelta(days=180)  # paid databases often still hold the job before this one
ENOUGH = 2  # sources, when none is the company's own site or the person's own profile
ITEMS = ("email", "phone")
# Column names, squashed (`csv_files.squash`), best first.
LEAD = {
    "account": ("account", "accountname", "company", "companyname"),
    "website": ("website", "companywebsite", "companydomain", "companydomainname", "domain"),
    "name": ("contactname", "fullname", "name"),
    "title": ("contacttitle", "jobtitle", "title"),
    "linkedin": ("contactlinkedinurl", "linkedinurl", "linkedinprofile", "linkedin"),
    "email": ("workemail", "contactemail", "email"),
    "phone": ("phone", "contactphone", "mobile"),
}
PROOF = {
    "account": LEAD["account"],
    "name": LEAD["name"],
    "source": ("source",),
    "url": ("sourceurl",),
    "checked": ("checkedon",),
    "name_seen": ("nameseen",),
    "company_seen": ("companyseen",),
    "site_seen": ("companywebsiteseen",),
    "title_seen": ("titleseen",),
    "there": ("stillthere",),
    "started": ("startedon",),
}
OPTIONAL = frozenset({"linkedin", "email", "phone", "started"})
SHORT_FORMS = {
    "vp": "vice president", "svp": "senior vice president", "evp": "executive vice president",
    "avp": "assistant vice president", "ceo": "chief executive officer", "cro": "chief revenue officer",
    "coo": "chief operating officer", "cfo": "chief financial officer", "cmo": "chief marketing officer",
    "cto": "chief technology officer", "dir": "director", "mgr": "manager", "sr": "senior", "jr": "junior",
    "rep": "representative", "ecommerce": "e commerce", "bd": "business development",
    "bdr": "business development representative", "sdr": "sales development representative",
    "ae": "account executive", "cofounder": "co founder", "exec": "executive",
}  # fmt: skip
SMALL_WORDS = frozenset({"of", "and", "the", "for", "at", "in"})
# The words that say how senior a job is or what kind it is. A title that adds a region is the same job; one that
# changes any of these isn't.
RANK = frozenset({"chief", "vice", "president", "director", "manager", "head", "owner", "founder", "partner",
                  "officer", "representative", "assistant", "coordinator", "specialist", "supervisor", "intern",
                  "consultant", "engineer", "analyst", "advisor", "associate", "junior", "lead"})  # fmt: skip
LEFT = re.compile(r"\b(?:former|formerly|ex|previous|previously|past|retired|until)\b")
# A title that says the person may not be the one to pay for: away, passing through, or with an end year.
AWAY = re.compile(r"\b(?:on leave|sabbatical|consultant|contractor|contract|freelance|fractional|interim|acting)\b"
                  r"|\d{4}\s*(?:-|–|to)\s*\d{4}")  # fmt: skip
CLOSED = re.compile(r"\b(?:acquired|merged|closed|defunct|out of business|bankrupt\w*|dissolved)\b", re.IGNORECASE)
NO_PERSON = frozenset({"sales", "marketing", "info", "team", "department", "dept", "manager", "office", "support",
                       "admin", "hiring", "owner", "director", "reception", "unknown"})  # fmt: skip


@dataclass(frozen=True)
class Line:
    """One row of a file: its number as a spreadsheet shows it, and its values by field."""

    number: int
    values: Mapping[str, str]

    def __getitem__(self, name: str) -> str:
        return self.values.get(name, "")

    @property
    def key(self) -> tuple[str, people.Words]:
        return dedupe.split_name(self["account"])[0], people.words(self["name"])


@dataclass(frozen=True)
class Verdict:
    lead: Line
    call: str  # BUY, CHECK, STOP or HAVE
    why: tuple[str, ...] = ()
    buy: tuple[str, ...] = ()  # what to look up: of ITEMS
    proof: tuple[str, ...] = ()  # the sources that hold
    notes: tuple[str, ...] = ()  # said beside a lead that may be bought


@dataclass
class Evidence:
    """What one lead's proof rows add up to."""

    own: list[str] = field(default_factory=list)  # the company's site, or the person's profile
    other: dict[str, str] = field(default_factory=dict)  # by the source's name, so one asked twice counts once
    no_title: set[str] = field(default_factory=set)  # sources that show them at the company, but not the job
    profile: bool = False  # the profile itself was opened and showed this person
    left: list[str] = field(default_factory=list)
    unclear: list[str] = field(default_factory=list)
    old: int = 0
    not_found: int = 0
    not_on_site: bool = False  # looked for on the company's own website and not there
    placed: bool = False  # a source ties the company to its website, so this isn't another one of the same name
    started: list[date] = field(default_factory=list)

    @property
    def enough(self) -> bool:
        return bool(self.own) or (len(self.other) >= ENOUGH and self.placed and not self.not_on_site)


def read(path: Path, fields: Mapping[str, Sequence[str]], *, optional: Collection[str] = OPTIONAL) -> list[Line]:
    """A CSV file's rows. One that can't be read for sure is refused whole; the message never holds a value from it."""
    try:
        text, _ = csv_files.decode(path.read_bytes(), path.name)
    except OSError:
        raise crm.ImportFailed("bad_file", f"{path.name} can't be read (is the path right?)") from None
    first = text.lstrip().split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count)
    try:
        rows = [(n, r) for n, r in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter,
                                                        strict=True), 1) if any(c.strip() for c in r)]  # fmt: skip
    except csv.Error:
        raise crm.ImportFailed("bad_file", f"{path.name} has a broken quote, so its rows can't be told apart; export "
                               "it again") from None  # fmt: skip
    header = [csv_files.squash(h) for h in rows[0][1]] if rows else []
    at: dict[str, list[int]] = {}
    for name, wanted in fields.items():
        at[name] = [header.index(w) for w in wanted if w in header]
        if any(header.count(w) > 1 for w in wanted):
            raise crm.ImportFailed("bad_file", f"{path.name} has two columns with the same name for {name}; rename one")
    if missing := [fields[n][0] for n in fields if not at[n] and n not in optional]:
        raise crm.ImportFailed("bad_file", f"{path.name} is missing column(s): {', '.join(missing)} (spaces and "
                               "capitals don't matter)")  # fmt: skip
    if long := [n for n, r in rows if any(c.strip() for c in r[len(header) :])]:
        raise crm.ImportFailed("bad_file", f"{path.name}: row {long[0]} has more cells than the header, so its values "
                               "may be in the wrong columns")  # fmt: skip
    if len(rows) < 2:
        raise crm.ImportFailed("bad_file", f"{path.name} has no rows under its header")
    return [Line(n, {name: next((r[i].strip() for i in ix if i < len(r) and r[i].strip()), "")
                     for name, ix in at.items()}) for n, r in rows[1:]]  # fmt: skip


def sites(cell: str) -> set[str]:
    """The company's own website domains in a cell; it may list several (`acme.example; acme-mail.example`)."""
    found = (crm.own_site(part) for part in re.split(r"[\s,;|]+", cell) if part)
    return {base for host in found if (base := dedupe.base_domain(host))}


def day(text: str) -> date | None:
    """`2026-12-23`, or `2026-08` for the first of that month; None for anything else."""
    for form in ("%Y-%m-%d", "%Y-%m"):
        try:
            return datetime.strptime(text, form).date()
        except ValueError:
            continue
    return None


def _title(text: str) -> set[str]:
    plain = re.findall(r"[^\W_]+", re.sub(r"\(.*?\)", " ", text.casefold().replace("e-commerce", "ecommerce")))
    return {w for t in plain for w in SHORT_FORMS.get(t, t).split()} - SMALL_WORDS


def same_job(one: str, other: str) -> bool:
    """One title, written fuller or shorter (`VP Sales`, `Vice President of Sales, West`), at the same rank."""
    a, b = _title(one), _title(other)
    short, long = sorted((a, b), key=len)
    extra = short - long  # words only the shorter one has: none, or a slip in spelling ("Developement")
    return bool(short) and a & RANK == b & RANK and all(
        any(w[0] == v[0] and dedupe.typo(w, v) for v in long - short) for w in extra)


def same_company(one: str, other: str) -> bool:
    """One name, or one that goes on after the other ("Alder Pest" and "Alder Pest & Mosquito Control")."""
    a, b = (dedupe.split_name(n)[0].split() for n in (one, other))
    return bool(a and b) and (a[: len(b)] == b or b[: len(a)] == a)


def same_person(one: str, other: str) -> bool:
    """The same first name (or its short form) and a shared surname."""
    a, b = people.words(one), people.words(other)
    return len(a) > 1 and len(b) > 1 and people.same(a[0], b[0]) and bool(set(a[1:]) & set(b[1:]))


def weigh(lead: Line, rows: Iterable[Line], today: date) -> Evidence:
    """Each proof row against the lead. Dates may run a day ahead: the person checking may be in another time zone."""
    out, home = Evidence(), sites(lead["website"])
    page = person_ids.profile_key(lead["linkedin"])
    for row in rows:
        here, tomorrow = f"proof row {row.number}", today + timedelta(days=1)
        checked, there = day(row["checked"]), " ".join(row["there"].casefold().split())
        if checked is None or checked > tomorrow:
            out.unclear.append(f"{here}: Checked On isn't a past day written like 2026-12-31")
            continue
        if today - checked > FRESH:
            out.old += 1
            continue
        if there not in ("yes", "no", "not found"):
            out.unclear.append(f"{here}: Still There must be yes, no or not found")
            continue
        host, profile = crm.domain(row["url"]), person_ids.profile_key(row["url"])
        base = dedupe.base_domain(host)
        on_site = base in home
        if there == "not found":
            out.not_found += 1
            out.not_on_site |= on_site
            continue
        seen = sites(row["site_seen"])
        started = day(row["started"])
        if not same_person(lead["name"], row["name_seen"]):
            out.unclear.append(f"{here} names another person, or no full name")
        elif profile and page and profile != page:
            out.unclear.append(f"{here} is a different LinkedIn profile from the lead's")
        elif seen and not seen & home:
            out.unclear.append(f"{here} is about another company ({', '.join(sorted(seen))})")
        elif there == "no" or LEFT.search(row["title_seen"].casefold()):
            out.left.append(f"{here} says they left")
        elif not seen and not on_site and not same_company(lead["account"], row["company_seen"]):
            out.unclear.append(f"{here} shows neither the company's website nor its name as listed")
        elif row["source"] and not row["title_seen"]:
            out.no_title.add(row["source"].casefold().split()[0])
        elif not same_job(lead["title"], row["title_seen"]):
            out.unclear.append(f"{here} shows another job title ({row['title_seen']})")
        elif row["started"] and (started is None or started > tomorrow):
            out.unclear.append(f"{here}: Started On isn't a past day or month written like 2026-08")
        elif AWAY.search(row["title_seen"].casefold()) and not AWAY.search(lead["title"].casefold()):
            out.unclear.append(f"{here} says more than the job title ({row['title_seen']})")
        elif not row["source"]:
            out.unclear.append(f"{here} names no source")
        else:
            out.started += [started] if started else []
            out.placed |= bool(seen) or on_site
            if on_site or (profile and page and seen):
                out.own.append(row["url"])
                out.profile |= bool(profile)
            else:
                # By its first word, so "Clay" and "Clay people search" are one database, not two.
                out.other.setdefault(row["source"].casefold().split()[0], row["url"] or row["source"])
    return out


def _unproven(e: Evidence) -> list[str]:
    if e.enough or e.left or e.unclear:
        return []
    if e.not_on_site:
        return ["not on the company's own page: open their LinkedIn profile, or ask the company"]
    if e.no_title - set(e.other):
        return [f"shown at the company, but {'only one source shows' if e.other else 'no source shows'} the job title"]
    if len(e.other) >= ENOUGH:
        return ["no source shows the company's website: another company may share its name"]
    if e.other:
        return ["only one source shows them there: add the company's own page, their "
                "LinkedIn profile or a second source"]
    if e.not_found:
        return ["looked for and not found at this company"]
    return [f"its proof is over {FRESH.days} days old: look again"] if e.old else ["no proof that they work there"]


def _row(lead: Line) -> list[str]:
    """What is wrong with the lead's own values."""
    out, name = [], people.words(lead["name"])
    if not lead["account"]:
        out.append("no company name")
    if not sites(lead["website"]):
        out.append("no website of the company's own")
    if len(name) < 2 or len(name[-1]) < 2:
        out.append("no full name: a hidden surname can't be checked")
    elif set(name) & NO_PERSON:
        out.append("the name looks like a team's or a job's, not a person's")
    if CLOSED.search(lead["account"]):
        out.append("the company's name says it closed or was bought")
    if not lead["title"]:
        out.append("no job title")
    if lead["linkedin"] and person_ids.profile_key(lead["linkedin"]) is None:
        out.append("its LinkedIn address isn't a person's profile (linkedin.com/in/...)")
    return out


def held(lead: Line) -> tuple[set[str], list[str]]:
    """Which of ITEMS the file already has, and what is wrong with them."""
    out, wrong = set(), []
    address = csv_files.one_address(lead["email"])
    if address and not plausible.placeholder_address(address):
        out.add("email")
        base = dedupe.base_domain(address.rsplit("@", 1)[1])
        if (home := sites(lead["website"])) and base not in home:
            wrong.append("the address we have isn't on the company's website domain: they may have moved. If the "
                         "company uses that domain too, add it to the website cell")  # fmt: skip
    if person_ids.phone_keys(lead["phone"]):
        out.add("phone")
    return out, wrong


def judge(leads: Sequence[Line], proof: Sequence[Line], *, today: date, want: Collection[str],
          stopped: Set[str] = frozenset()) -> tuple[list[Verdict], list[int]]:  # fmt: skip
    """Every lead's verdict, in the file's order, and the proof rows that fit no lead. `stopped`: the
    hashes of the addresses, profiles and phone numbers of people who asked not to be contacted."""
    by_lead: dict[tuple[str, people.Words], list[Line]] = defaultdict(list)
    for row in proof:
        by_lead[row.key].append(row)
    known = people.Names({str(x.number): {x["name"]} for x in leads})
    first: dict[object, Line] = {}
    out = []
    for lead in leads:
        page = person_ids.profile_key(lead["linkedin"])
        ids = {person_ids.digest(i) for i in person_ids.of([("linkedin", lead["linkedin"]), ("phone", lead["phone"])])}
        ids |= set(suppression.match_digests(lead["email"]))
        evidence = weigh(lead, by_lead.get(lead.key, ()), today)
        have, check = held(lead)
        check += _row(lead)
        stop = []
        if plausible.test_record(lead["account"], lead["website"]) or plausible.test_record(lead["name"]):
            stop.append("looks like a test record")
        if ids & stopped:
            stop.append("asked not to be contacted")
        twin = first.setdefault(lead.key, lead)
        if twin is not lead:
            stop.append(f"the same person as row {twin.number}")
        elif page:
            if (same := first.setdefault(page, lead)) is not lead:
                check.append(f"the same LinkedIn profile as row {same.number}")
            wrong, odd = known.page(str(lead.number), page)
            check += [w for w in (wrong, None if evidence.profile else odd) if w]
        if evidence.left and not evidence.enough:
            stop += evidence.left
        elif evidence.left:
            check.append(f"{evidence.left[0]}, and another source says they are there")
        check += evidence.unclear + _unproven(evidence)
        needs = tuple(i for i in ITEMS if i in want and i not in have)
        call = STOP if stop else CHECK if check else BUY if needs else HAVE
        notes = []
        if evidence.started and today - max(evidence.started) < NEW_JOB:
            notes.append("new in this job: a paid lookup may bring back their last employer's address, so refuse one "
                         "on another domain")  # fmt: skip
        out.append(Verdict(lead, call, tuple(stop + check), needs if call == BUY else (),
                           (*evidence.own, *evidence.other.values()), tuple(notes)))  # fmt: skip
    keys = {x.key for x in leads}
    return out, [row.number for row in proof if row.key not in keys]


def cost(verdicts: Iterable[Verdict], prices: Mapping[str, Decimal]) -> Decimal:
    """The most the list can cost: every lookup finds something."""
    return sum((prices[i] for v in verdicts for i in v.buy), Decimal(0))
