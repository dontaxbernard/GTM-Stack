"""Winning back a customer who slipped (`slipping`): which CRM company they are, whom to contact there, who owns the
account, and the email to send.

The invoices know a customer's name and the CRM knows the people, so everything rests on matching the two. What keeps it
honest:

- **A match is one company with that name.** `Inc` and capital letters don't count. Two companies with the name, only a
  similar one, or a one-word name with another ending is a question for a person, and nobody is put forward until it is
  answered.
- **A no holds.** Someone who asked not to be contacted, on any of their records, is never put forward, and nor is
  anyone at a company that asked.
- **The contact is chosen by job title, then by who was talked to last**, and the reason is written beside the name.
  When neither says anything about several people, nobody is picked, and that is said.
- **The email holds only what the invoices show**: how often they ordered and the month of the last order. No amounts.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from gtm_stack.core import days
from gtm_stack.quality import dedupe
from gtm_stack.revenue import Row, Rules, _Finder, refusal, slipping, words
from gtm_stack.revenue.invoices import Book

READY, CALL, CHECK, NO = "Email ready", "Call them", "Check first", "Do not contact"
STATUSES = (READY, CALL, CHECK, NO)
MAYBE = 3  # companies named when it isn't sure
LATELY = 14  # days: after a talk this recent, whoever had it knows more than the invoices do
# shortcut: common English job titles only; add a list per business when one uses other words.
TITLES = (
    ("buys for the company", re.compile(r"\b(?:purchas\w*|procure\w*|buyer|sourcing|supply chain|inventory|materials?"
                                        r"(?= (?:manager|director|planner|buyer|coordinator)))\b")),
    ("runs the company", re.compile(r"^(?!.*\b(?:assistant|vice|sales|product|account)\b).*\b(?:owner|co ?owner|ceo"
                                    r"|chief executive\w*|founder|co ?founder|president|principal"
                                    r"|managing (?:director|partner))\b")),
    ("runs operations", re.compile(r"\b(?:operations|general manager|(?:plant|shop|branch|warehouse|office|facilit\w+"
                                   r"|maintenance|service|production) (?:manager|supervisor|director))\b")),
)  # fmt: skip
GONE = re.compile(r"\b(?:no longer (?:there|with|at|employed)|left the (?:company|firm)|former (?:employee|contact)"
                  r"|deceased|retired|(?:wrong|bad) (?:person|contact))\b")  # fmt: skip
STOPPED = "they asked not to be contacted"
SHORT = 4  # letters: a name this short in capitals is likely initials (IBM), so it is left as it is

EMAILS = {
    slipping.STOPPED: ("Your orders from {us}", (
        "Hi{first},\n\n{customer} used to order from us {rhythm}, and the last order I can find is from {month}. Did "
        "we get something wrong, or have you not needed anything since?\n\nIf there was a problem with a price or a "
        "delivery, tell me what happened and I'll look into it. If you need something now, reply with what it is and "
        "I'll send you a price.")),
    slipping.LESS: ("Your orders from {us}", (
        "Hi{first},\n\n{customer} has ordered less from us lately than it used to. Have you needed less, or has "
        "something about our prices or deliveries changed for you?\n\nIf something went wrong, tell me what happened "
        "and I'll look into it. If you need anything now, reply with what it is and I'll send you a price.")),
}  # fmt: skip
FILLED = ("first", "customer", "rhythm", "month", "us")
# A company's name that can stand in a sentence. "Birch (OLD - do not use)" and "birch.example" can't.
READS_WELL = re.compile(r"(?!.*(?:\d{5}|\w\w\.\w\w))[^\W_][\w .,&'’+-]{0,58}[^\W_][.]?")


@dataclass
class Person:
    contact_id: str
    email_hash: str | None
    phone_ids: tuple[str, ...]
    role: str
    last: str  # when somebody last talked to them, or ""
    reach: tuple[str, ...]  # "phone", "email"
    owner_id: str | None
    why: str = ""


@dataclass
class Case:
    """One customer, and what to do about them."""

    slip: slipping.Slipping
    status: str = CHECK
    company: str = ""  # the matched company's own id; "" when the match isn't sure
    record: str = ""  # its name in the CRM
    maybe: tuple[str, ...] = ()  # the records it may be, when a person has to say
    person: Person | None = None
    others: int = 0  # more people there who may be contacted
    owners: tuple[str, ...] = ()
    check: list[str] = field(default_factory=list)  # doubts about the invoices, and about which company it is
    now: list[str] = field(default_factory=list)  # what is left to settle once the contact is chosen

    def start(self) -> None:
        self.person, self.status, self.others, self.now = None, CHECK, 0, list(self.check)


def ends(book: Book) -> dict[str, set[str]]:
    """Every spelling the invoices have for each customer, by the name `slipping` lists them under."""
    return {c.name: set(c.names) for c in slipping.customers(book)}


class Crm:
    """A copy of the CRM, by the company and the people an invoice's customer may be. `phones`: whether anyone could see
    who asked not to be called; `closed`: names and websites of companies that said no as a company."""

    def __init__(self, tables: Mapping[str, Sequence[Row]], *, now: datetime, contacted: Mapping[str, str],
                 stopped: Collection[str], phones: bool, closed: Collection[str] = ()) -> None:  # fmt: skip
        live, gone = ({t: [r for r in rows if (r.get("deleted_in_crm_at") is None) == here]
                       for t, rows in tables.items()} for here in (True, False))  # fmt: skip
        self.f = _Finder(live["accounts"], live["contacts"], live["opportunities"], live["leads"], now=now,
                         rules=Rules(), contacted=contacted, stopped=stopped, deleted=gone["leads"])  # fmt: skip
        self.phones, self.contacted = phones, contacted
        self.left: set[str] = set()  # records found to be gone since the copy was made
        # A status that says so ("do not contact") counts for every record of that person, like a ticked box.
        self.f.off |= {i for p in tables["leads"] if refusal(p.get("status")) for i in self.f.marks(p)}
        self.records: dict[str, list[Row]] = defaultdict(list)
        self.forms: dict[tuple[str, str], set[str]] = defaultdict(set)
        self.filed: dict[str, set[tuple[str, str]]] = defaultdict(set)
        self.closed: set[str] = set()
        for a in live["accounts"]:
            key, (plain, form) = self.f.companies.find(str(a["account_id"])), dedupe.split_name(a.get("name") or "")
            self.records[key].append(a)
            if {plain, dedupe.base_domain(a.get("domain"))} & set(closed):
                self.closed.add(key)
            self.forms[plain, key].add(form)
            if plain:
                for k in slipping._filed(plain):
                    self.filed[k].add((plain, key))
        self.people: dict[str, dict[str, list[Row]]] = defaultdict(lambda: defaultdict(list))
        titles = {c["contact_id"]: c.get("role") for c in live["contacts"]}  # Salesforce's contacts have theirs here
        for p in live["leads"]:
            if key := self.f.companies.find(str(p["account_id"])):
                who = p.get("email_hash") or p.get("phone_ids") or str(p["lead_id"])
                self.people[key][who].append({**p, "role": p.get("role") or titles.get(p["lead_id"])})

    def stop(self, ids: Iterable[str]) -> None:
        """Leave these people alone, by the hash of their address or number."""
        self.f.off |= {x for i in ids for x in (i, f"only {i}")}

    def named(self, spellings: Iterable[str]) -> dict[str, bool]:
        """The companies with one of these names, and whether each has it to the letter, `Inc` and all."""
        out: dict[str, bool] = {}
        for s in sorted(spellings):
            plain, form = dedupe.split_name(s)
            for key in self.f.companies.named.get(plain, ()):
                forms = self.forms[plain, key]
                if form in forms or "" in forms or not form:
                    out[key] = out.get(key, False) or form in forms
        return out

    def near(self, spellings: Iterable[str]) -> list[str]:
        """A few companies with nearly the name."""
        out: dict[str, None] = {}
        for plain in sorted({dedupe.split_name(s)[0] for s in spellings} - {""}):
            for k in sorted(slipping._sought(plain)):
                for name, key in sorted(self.filed.get(k, ())):
                    if k[:5] != "half " or dedupe.typo(plain, name):
                        out.setdefault(key)
        return list(out)[:MAYBE]

    def find(self, case: Case, spellings: Collection[str], record: str) -> None:
        """Fill in the company. `record`: the one a person says it is, which settles it."""
        found = {self.f.companies.find(record): True} if record else self.named(spellings)
        keys = sorted(found)
        names = [self.f.companies.name(k) for k in keys]
        words_in = max((len(dedupe.split_name(s)[0].split()) for s in spellings), default=0)
        if len(keys) == 1 and (found[keys[0]] or words_in > 1):
            case.company, case.record = keys[0], names[0]
            return
        case.maybe = tuple(keys[:MAYBE] or self.near(spellings))
        case.check.append(f"{len(keys)} companies in the CRM have this name" if len(keys) > 1 else
                          f"“{names[0]}” in the CRM may be another company: only one word is the same" if keys else
                          "no company in the CRM has this name, but some are close" if case.maybe else
                          "no company in the CRM has this name")  # fmt: skip

    def said_no(self, p: Row) -> bool:
        return self.f.left_alone(p)

    def person(self, rows: Sequence[Row]) -> Person | None:
        """One person from all their records; None when they are gone or there is no way to reach them."""
        if any(GONE.search(words(p.get(k))) for p in rows for k in ("status", "role")):
            return None
        rows = [p for p in rows if str(p["lead_id"]) not in self.left]
        reach = {how for p in rows for how in self.f.reach(p)} - (set() if self.phones else {"phone"})
        if not reach:
            return None
        roles = sorted((str(p["role"]) for p in rows if p.get("role")), key=lambda r: (_group(r), r))
        talked = [at for p in rows if (at := self.f.activity(p)[0]) and at <= self.f.today]
        talked += [self.contacted.get(p.get("email_hash") or "", "") for p in rows]
        first = min(rows, key=lambda p: str(p["lead_id"]))
        return Person(str(first["lead_id"]), first.get("email_hash"),
                      tuple(sorted({n for p in rows for n in self.f.numbers(p)})), roles[0] if roles else "",
                      max(talked, default=""), tuple(sorted(reach)),
                      next((str(p["owner_id"]) for p in rows if p.get("owner_id")), None))  # fmt: skip

    def choose(self, case: Case) -> list[str] | None:
        """Whom to contact there, and what to settle first; None when they asked to be left alone."""
        key = case.company
        c, everyone, check = self.f.known[key], self.people[key], list[str]()
        case.owners = tuple(sorted({str(a["owner_id"]) for a in self.records[key] if a.get("owner_id")}))
        willing = [rows for rows in everyone.values() if not any(self.said_no(p) for p in rows)]
        if key in self.closed or c.refused or (everyone and not willing):
            return None
        if c.open:
            check.append("they have an open deal, so a rep may be talking to them: ask the owner")
        if c.touched > self.f.ago(LATELY):
            check.append(self.f.talked(c.touched) + ": ask the owner")
        some = [p for rows in willing if (p := self.person(rows))]
        if not some:
            silent = "" if self.phones else ", and no “do not call” field was read, so nobody is put forward for a call"
            return [*check, "the CRM has nobody at this company with an address or a number" if not everyone else
                    f"nobody there can be reached: they opted out, left, or have no address{silent}"]  # fmt: skip
        some.sort(key=lambda p: p.contact_id)
        some.sort(key=lambda p: p.last, reverse=True)
        some.sort(key=lambda p: (_group(p.role), "email" not in p.reach))
        best, group = some[0], _group(some[0].role)
        same = sum(_group(p.role) == group for p in some)
        what = TITLES[group][0] + f" (1 of {same} there who do)" * (same > 1) if group < len(TITLES) else ""
        said = f"last talked to on {days.shown(best.last)}" if best.last else ""
        if not (what or said) and same > 1:
            return [*check, f"nothing shows which of the {same} people there to contact: ask the owner"]
        best.why = "; ".join(filter(None, (what, said))) or "the only person there who can be contacted"
        case.person = best
        case.others = len(some) - 1
        case.owners = case.owners or ((best.owner_id,) if best.owner_id else ())
        return check


def _group(role: str) -> int:
    text = words(role)
    return next((n for n, (_, found) in enumerate(TITLES) if found.search(text)), len(TITLES))


def shared(cases: Sequence[Case], crm: Crm, spelled: Mapping[str, Collection[str]]) -> None:
    """Mark customers whose CRM company is also another customer's on the invoices: one may be ordering for both."""
    by_name = defaultdict(set)
    for customer, names in spelled.items():
        for s in names:
            by_name[dedupe.split_name(s)[0]].add(customer)
    at: dict[str, set[str]] = defaultdict(set)
    for c in cases:
        if c.company:
            at[c.company].add(c.slip.customer)
    for c in cases:
        if c.company:
            names = {dedupe.split_name(a.get("name") or "")[0] for a in crm.records[c.company]} - {""}
            other = sorted((at[c.company] | {x for n in names for x in by_name.get(n, ())}) - {c.slip.customer})
            if other:
                c.check.append(f"“{other[0]}” on the invoices is the same company in the CRM, and may order for both")


def build(found: slipping.Found, spelled: Mapping[str, Collection[str]], crm: Crm,
          records: Mapping[str, str]) -> list[Case]:  # fmt: skip
    """Everyone on the slipping list with their company. `records`: the CRM record a person says a customer is, by the
    customer's name. Call `pick` next."""
    out = [Case(slip) for slip in found.rows]
    for c in out:
        crm.find(c, spelled[c.slip.customer], records.get(c.slip.customer, ""))
    shared([c for c in out if c.slip.customer not in records], crm, spelled)
    for c in out:
        c.check += c.slip.check
        if c.company and not name_of(c):
            c.check.append("their name doesn't read well in an email: correct it in the CRM")
    return out


def pick(cases: Iterable[Case], crm: Crm, fine: Collection[str]) -> None:
    """Choose whom to contact at each matched company; run it again when more is known. `fine`: the customers a person
    looked at and says to contact, by name. That settles every doubt but who they are and whom to contact there, and
    never a no."""
    for c in cases:
        c.start()
        if not c.company:
            continue
        if (more := crm.choose(c)) is None:
            c.status, c.now = NO, [STOPPED]
            continue
        c.now += more
        if c.person and (c.slip.customer in fine or not c.now):
            c.now, c.status = [], READY if "email" in c.person.reach else CALL


def rhythm(usual: int) -> str:
    named = ((3, "several times a week"), (10, "every week"), (20, "every two weeks"), (45, "about once a month"),
             (330, f"about every {round(usual / 30)} months"))  # fmt: skip
    return next((said for most, said in named if usual <= most), "about once a year")


def called(name: str) -> str:
    """A company's name as people write it in an email: no legal ending, and not in capitals."""
    short = " ".join(name.split())
    if dedupe.split_name(short)[1]:
        short = re.sub(r"[\s,]+\S+\Z", "", short)
    if (short.isupper() and len(short) > SHORT) or short.islower():
        short = " ".join(w if any(ch.isdigit() for ch in w) else w[:1].upper() + w[1:].lower() for w in short.split())
    return short


def name_of(case: Case) -> str:
    """What the email calls the customer: the CRM's name for them, else the invoices', or "" when neither reads well."""
    names = map(called, (case.record, case.slip.customer))
    return next((n for n in names if READS_WELL.fullmatch(n)), "")


def first_name(name: str) -> str:
    """The name to greet someone by, or "" when it may not be one."""
    first = name.split()[0] if name.strip() and "," not in name and "@" not in name else ""
    if len(first) < 2 or not re.fullmatch(r"[^\W\d_]+(?:['’-][^\W\d_]+)*", first) or words(first) in (
            "mr", "mrs", "ms", "dr", "the", "test", "accounts", "purchasing", "office", "sales", "info", "na", "none",
            "unknown", "admin", "accounting", "customer", "team"):  # fmt: skip
        return ""
    return first.capitalize() if first.isupper() or first.islower() else first


def month(last: date, today: date) -> str:
    return f"{last:%B}" if (today - last).days < 300 else f"{last:%B %Y}"


def write(case: Case, *, us: str, name: str, today: date,
          emails: Mapping[str, tuple[str, str]] = EMAILS) -> tuple[str, str]:  # fmt: skip
    """The subject and body for one customer. `name`: the contact's, as the CRM has it."""
    s, first = case.slip, first_name(name)
    put = {"first": f" {first}" if first else "", "customer": name_of(case),
           "rhythm": rhythm(s.usual), "month": month(s.last, today), "us": us}  # fmt: skip
    subject, body = (re.sub(r"\{(\w+)\}", lambda m: put[m[1]], text) for text in emails[s.kind])
    return subject, body


__all__ = ["CALL", "CHECK", "EMAILS", "FILLED", "NO", "READY", "STATUSES", "Case", "Crm", "Person", "build",
           "called", "ends", "first_name", "month", "name_of", "pick", "rhythm", "shared", "write"]  # fmt: skip
