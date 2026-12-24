"""A made-up CRM the way a 7 to 15 year old company keeps it: thousands of leads at every job level, and years of mess.

`make(seed, leads)` gives the three files such a company exports (companies, contacts, deals) and one flat list of leads
from an event, together with what was planted in them. The answer key comes from what was planted, never from the code
under test. The same seed gives the same files on any machine. Everyone and every company is made up: addresses are on
`.example`, phone numbers in the fictional 555-01xx range.
"""

from __future__ import annotations

import csv
import random
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

TODAY = date(2026, 12, 1)
FIRST = ("Ana", "Bo", "Cy", "Dee", "Eli", "Fay", "Gus", "Hal", "Ivy", "Jo", "Kai", "Lea", "Mia", "Ned", "Ola", "Pat", "Quin",
         "Rae", "Sam", "Tess", "Uma", "Vic", "Wen", "Xan", "Yara", "Zoë", "José", "Søren", "Li", "Aiko", "Renée", "Omar",
         "Priya", "Dmitri", "Mary Ann", "J.R.", "Siobhán", "Nguyen", "Fatima", "Luca")  # fmt: skip
LAST_A = ("Al", "Bar", "Cal", "Dor", "El", "Fern", "Gar", "Hol", "Ing", "Jas", "Kel", "Lun", "Mar", "Nor", "Os", "Pel", "Quil",
          "Ros", "Sten", "Tor", "Ul", "Var", "Wes", "Yor", "Zim")  # fmt: skip
LAST_B = ("by", "croft", "dale", "den", "field", "ford", "gate", "ham", "ington", "kins", "land", "ley", "man", "mere", "more",
          "ness", "ridge", "sen", "shaw", "son", "stead", "ton", "vik", "well", "wood")  # fmt: skip
CO_A = ("Alder", "Birch", "Cedar", "Delta", "Ember", "Falcon", "Granite", "Harbor", "Iron", "Juniper", "Keystone", "Lakeside",
        "Maple", "North", "Orchard", "Pioneer", "Quarry", "River", "Summit", "Timber", "Union", "Valley", "Willow", "Yellow",
        "Zephyr", "Bright", "Copper", "Desert", "Eagle", "Frontier", "Amber", "Beacon", "Canyon", "Dawn", "Evergreen", "Fox",
        "Golden", "Hawk", "Indigo", "Jade", "Kestrel", "Lantern", "Mesa", "Noble", "Oak", "Prairie", "Quartz", "Redwood",
        "Silver", "Trail", "Upland", "Vista", "Western", "Yucca", "Zenith", "Anchor", "Blue", "Clear", "Dove", "Elk")  # fmt: skip
CO_B = ("Ridge", "Point", "Star", "Creek", "Peak", "Stone", "Field", "Gate", "Bay", "Crest", "Line", "Works", "Path", "Bridge",
        "Port", "Mill", "Hill", "Lane", "Rock", "Grove")  # fmt: skip
CO_C = ("Logistics", "Supply", "Roofing", "Foods", "Dental", "Freight", "Plumbing", "Software", "Staffing", "Printing", "Steel",
        "Insurance", "Realty", "Security", "Packaging", "Electric")  # fmt: skip
# (share of the leads, job titles) by level: most of a real list is the people who do the work, not who signs.
LEVELS: dict[str, tuple[int, tuple[str, ...]]] = {
    "individual": (55, ("Account Executive", "SDR", "Sales Rep", "Customer Success Associate", "Software Engineer",
                        "Marketing Coordinator", "Buyer", "Estimator", "Analyst", "Office Administrator", "Recruiter",
                        "Accountant", "Dispatcher", "Field Technician", "Inside Sales Representative")),
    "manager": (20, ("Sales Manager", "Office Manager", "Marketing Manager", "Operations Manager", "Team Lead, Support")),
    "director": (12, ("Director of Sales", "Dir. Operations", "Director, Procurement")),
    "vp": (8, ("VP Sales", "Vice President of Operations", "SVP, Revenue")),
    "executive": (5, ("CEO", "Owner", "Founder & CEO", "CFO", "President")),
}  # fmt: skip
OWNERS = ("Jane Doe", "Raj Patel", "Kim Lee", "Former Rep", "integration user", "")
NO_ADDRESS = ("", "", "none", "N/A", "asdf", "no email", "x@", "@", "ask at front desk", "bounced", "-")
INBOXES = ("info", "sales", "office", "support", "admin")
COMPANY = ("Record ID", "Company name", "Company Domain Name", "Industry", "Number of Employees", "Country/Region",
           "Company owner", "Create Date", "Last Activity Date", "Legacy ID")  # fmt: skip
CONTACT = ("Record ID", "First Name", "Last Name", "Email", "Job Title", "Phone Number", "Associated Company IDs (Primary)",
           "Primary Associated Company", "Contact owner", "Lead Status", "Unsubscribed from all email", "Do Not Call",
           "Create Date", "Last Activity Date", "Notes")  # fmt: skip
DEAL = ("Record ID", "Deal Name", "Deal Stage", "Amount", "Close Date", "Create Date", "Deal owner",
        "Associated Company IDs (Primary)", "Is Closed", "Is Closed Won", "Closed Lost Reason", "Last Activity Date")  # fmt: skip
LEAD = ("Company", "Website", "Full Name", "Job Title", "Email", "Phone", "Unsubscribed", "Source File")


@dataclass
class Company:
    id: str
    name: str
    site: str
    copies: list[str] = field(default_factory=list)  # the ids of its other records


@dataclass
class Person:
    id: str
    name: tuple[str, str]
    email: str  # as an answer key holds it: lower case, no spaces
    level: str
    title: str
    company: Company
    no_mail: bool = False
    no_calls: bool = False


@dataclass
class Made:
    """The files, and what is in them."""

    companies: list[Company]
    people: list[Person]
    tables: dict[str, list[tuple[str, ...]]]  # by file name, header first
    planted: Counter[str]
    who: dict[str, str]  # each company's and contact's record id -> the one company or person it is about

    @property
    def addresses(self) -> set[str]:
        return {p.email for p in self.people if p.email}

    def write(self, folder: Path, only: tuple[str, ...] = ()) -> list[Path]:
        folder.mkdir(parents=True, exist_ok=True)
        out = []
        for name in only or tuple(self.tables):
            out.append(folder / name)
            with out[-1].open("w", encoding="utf-8", newline="") as f:
                csv.writer(f).writerows(self.tables[name])
        return out


def plain(name: str) -> str:
    """A name as an address or a page's link has it: `Zoë` is `zoe`."""
    text = unicodedata.normalize("NFKD", name.replace("ø", "o")).encode("ascii", "ignore").decode()
    return "".join(c for c in text.lower() if c.isalnum())


def _day(r: random.Random, years: int, *, blank: float = 0.1) -> str:
    """A date since the company began, as HubSpot exports it, or nothing."""
    if r.random() < blank:
        return ""
    return f"{TODAY - timedelta(days=int(r.random() ** 1.5 * years * 365))} {r.randrange(24):02}:{r.randrange(60):02}"


def make(seed: int, leads: int) -> Made:
    r = random.Random(seed)
    years = r.randint(7, 15)
    number = iter(r.sample(range(10_000_000, 99_999_999), leads * 4))
    planted: Counter[str] = Counter({"years": years})

    def new_id() -> str:
        return str(next(number))

    # --- companies: the real ones, then the copies ten years of imports and reps left ---
    names = [f"{a} {b} {c}" for a in CO_A for b in CO_B for c in CO_C]
    companies = [Company(new_id(), n, f"{n.lower().replace(' ', '')}.example") for n in r.sample(names, max(20, leads // 3))]
    rows: list[tuple[str, ...]] = []
    who: dict[str, str] = {}

    def record(i: str, name: str, site: str, of: str) -> None:
        who[i] = of
        rows.append((i, name, site, r.choice((*CO_C, "", "", "Other")), r.choice(("", "12", "51-200", "1,200", "n/a", "250")),
                     r.choice(("United States", "USA", "US", "united states", "", "Mexico")), r.choice(OWNERS),
                     _day(r, years), _day(r, years, blank=0.4), f"SF-{r.randrange(10**6)}"))  # fmt: skip

    for c in companies:
        blank = r.random() < 0.06
        planted["company with no website"] += blank
        record(c.id, c.name, "" if blank else c.site, c.id)
        if blank:
            continue
        for _ in range(r.choices((0, 1, 2, 5), (80, 14, 5, 1))[0]):
            i = new_id()
            c.copies.append(i)
            record(i, r.choice((c.name.upper(), f"{c.name} Inc.", f"  {c.name} ", c.name.lower(), f"{c.name}, LLC", c.name)),
                   r.choice((c.site, f"https://www.{c.site}/", f"WWW.{c.site.upper()}", f"http://{c.site}/contact?x=1")), c.id)
            planted["company copy"] += 1
    for c in r.sample(companies, max(2, leads // 400)):  # another firm with the same name, in another state
        planted["namesake company"] += 1
        companies.append(Company(new_id(), c.name, f"{c.site.removesuffix('.example')}-tx.example"))
        record(companies[-1].id, c.name, companies[-1].site, companies[-1].id)
    for _ in range(leads // 50):
        name = r.choice(("Test Company", "asdf", "TEST - DO NOT USE", "zzz delete me", "Sample Account", ""))
        record(new_id(), name, r.choice(("", "test.example", "asdf")), f"junk {name}")
        planted["junk company"] += 1

    # --- people ---
    levels = list(LEVELS)
    people: list[Person] = []
    contacts: list[tuple[str, ...]] = []
    flat: list[tuple[str, ...]] = []
    taken: set[str] = set()

    def contact(p: Person, i: str, email: str, *, no_mail: bool, no_calls: bool, title: str, first: str = "") -> None:
        who[i] = p.id if p.email else f"{p.name} {email.strip().lower()}"  # a shared inbox typed in twice is one
        at = r.choice([p.company.id, p.company.id, *p.company.copies])
        note = r.choice(("", "", "", "met at expo", "=HYPERLINK(1)", "line one\nline two", 'said "call me"', "x" * 3000))
        contacts.append((i, first or p.name[0], p.name[1], email, title, p_phone[p.id], at, p.company.name, r.choice(OWNERS),
                         r.choice(("", "New", "Open", "Connected", "Unqualified", "Attempted to contact", "NEW", "Bad timing")),
                         "true" if no_mail else r.choice(("", "false")), "Yes" if no_calls else "",
                         _day(r, years), _day(r, years, blank=0.4), note))  # fmt: skip

    p_phone: dict[str, str] = {}
    while len(contacts) + len(flat) < leads:
        level = r.choices(levels, [LEVELS[x][0] for x in levels])[0]
        c = r.choice(companies)
        first, last = r.choice(FIRST), r.choice(LAST_A) + r.choice(LAST_B)
        if people and r.random() < 0.01:  # someone else of that name in the same office, a father and son say
            c, (first, last) = people[-1].company, people[-1].name
            planted["namesake person"] += 1
        email = f"{plain(first.split()[0])}.{last.lower()}@{c.site}"
        while email in taken:
            email = email.replace("@", f"{r.randrange(10)}@", 1)
        taken.add(email)
        p = Person(new_id(), (first, last), email, level, r.choice(LEVELS[level][1]), c, r.random() < 0.05, r.random() < 0.03)
        p_phone[p.id] = r.choice(("", f"({200 + r.randrange(790)}) 555-01{r.randrange(100):02}"))
        people.append(p)
        planted[f"level {level}"] += 1
        planted["asked for no email"] += p.no_mail
        if r.random() < 0.2:  # a badge scan or a bought list, never matched to the CRM
            p.no_calls = False  # the list has no column for it
            flat.append((c.name, c.site, f"{first} {last}", p.title, email, p_phone[p.id], "yes" if p.no_mail else "no",
                         f"expo-{TODAY.year - r.randrange(years)}.xlsx"))  # fmt: skip
            continue
        copies = r.choices((0, 1, 2), (78, 18, 4))[0]
        said = r.randrange(copies + 1)  # which one of the rows holds the opt-out: the others never heard
        for n in range(copies + 1):
            contact(p, p.id if n == 0 else new_id(),
                    email if n == 0 else r.choice((email, email.upper(), f" {email} ", email.title())),
                    no_mail=p.no_mail and n == said, no_calls=p.no_calls and n == said,
                    title=p.title if n == 0 else r.choice((p.title, p.title.upper(), "")))  # fmt: skip
        planted["contact copy"] += copies
    for n in range(leads // 20):  # rows nobody can write to, and shared inboxes
        c = r.choice(companies)
        address = r.choice(NO_ADDRESS)
        p = Person(new_id(), (r.choice(FIRST), r.choice(("", "Test", "?"))), "", "junk", "", c)
        p_phone[p.id] = ""
        if n % 4 == 0:
            address = f"{r.choice(INBOXES)}@{c.site}"
        contact(p, p.id, address, no_mail=False, no_calls=False, title=r.choice(("", "n/a", "test")))
        planted["shared inbox row" if n % 4 == 0 else "row with no address"] += 1

    # --- deals ---
    deals: list[tuple[str, ...]] = []
    for n in range(leads // 4):
        c = r.choice(companies)
        state = r.choices(("open", "won", "lost"), (30, 30, 40))[0]
        row = (new_id(), f"{c.name} - {r.choice(('New Business', 'Renewal', 'Expansion', 'Q3'))} {n}",
               {"open": r.choice(("Discovery", "Proposal", "Negotiation")), "won": "Closed Won", "lost": "Closed Lost"}[state],
               r.choice(("", "0", "$12,500.00", "48000", "1200.5", "USD 9,000", f"{r.randrange(500, 90000)}")),
               _day(r, years, blank=0.05), _day(r, years, blank=0.05), r.choice(OWNERS), r.choice([c.id, *c.copies]),
               str(state != "open").lower(), str(state == "won").lower(),
               r.choice(("Price", "No budget", "Went with a competitor", "")) if state == "lost" else "",
               _day(r, years, blank=0.3))  # fmt: skip
        deals.append(row)
        if r.random() < 0.05:
            deals.append((new_id(), *row[1:]))
            planted["deal copy"] += 1
    for table in (rows, contacts, flat, deals):
        r.shuffle(table)
    by_address = {p.email: p.id for p in people}
    who |= {f"expo-leads-row-{n}": by_address[row[4]] for n, row in enumerate(flat, 2)}
    who |= {f"{file}-row-{n}": who[row[0]] for file, table in (("companies", rows), ("contacts", contacts))
            for n, row in enumerate(table, 2)}  # fmt: skip
    planted |= Counter({"companies": len(companies), "people": len(people)})
    return Made(companies, people, {"companies.csv": [COMPANY, *rows], "contacts.csv": [CONTACT, *contacts],
                                    "deals.csv": [DEAL, *deals], "expo-leads.csv": [LEAD, *flat]}, planted, who)  # fmt: skip
