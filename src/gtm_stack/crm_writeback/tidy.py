"""What a messy or empty field should say, worked out from the business's own records and nothing else.

    respell   a job title, phone number or company name written the way the rest of the CRM writes it
    fill      an empty field, from what the CRM says elsewhere about the same company

Each answer is an `Idea`. A `sure` one goes on the list as the value to approve. Any other is a guess: it is put to a
person as a question and is never the proposed value. Where nothing in the CRM says what is right, there is no idea.

What never happens here: a digit of a phone number changes or goes, a value is emptied, or words that ask to be left
alone are touched. Design: docs/designs/26-field-cleanup.md.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from gtm_stack import crm_writeback as wb
from gtm_stack.crm import csv_files
from gtm_stack.crm_writeback.cleanup import says_no
from gtm_stack.quality import dedupe

# What a field holds, by its name in small letters: HubSpot's, Salesforce's and the ones the CSV lists show.
ROLES: dict[str, dict[str, str]] = {
    "accounts": {"name": "name", "domain": "site", "website": "site", "city": "city", "billingcity": "city",
                 "state": "state", "billingstate": "state", "country": "country", "billingcountry": "country"},
    "contacts": {"jobtitle": "title", "title": "title", "company": "name", "email": "email", "city": "city",
                 "mailingcity": "city", "state": "state", "mailingstate": "state", "country": "country",
                 "mailingcountry": "country"},
}  # fmt: skip
PLACES = ("city", "state", "country")
HELPED = frozenset({"name", "site", "phone", *PLACES})  # what other records can say something about
# What is read beside the fields on the list, to work the ideas out from, where the CRM has it and lets us.
LOOK: dict[str, dict[str, tuple[str, ...]]] = {
    "hubspot": {"accounts": ("name", *PLACES), "contacts": ("email", "company", *PLACES)},
    "salesforce": {"accounts": ("Name", "BillingCity", "BillingState", "BillingCountry"),
                   "contacts": ("Email", "MailingCity", "MailingState", "MailingCountry")},
}  # fmt: skip

SHORT = {"sr": "Senior", "snr": "Senior", "jr": "Junior", "mgr": "Manager", "mngr": "Manager", "dir": "Director",
         "asst": "Assistant", "assoc": "Associate", "coord": "Coordinator", "supv": "Supervisor", "mktg": "Marketing",
         "mgmt": "Management"}  # fmt: skip
# Written in capitals wherever they stand in a title. The second group are also plain words, so in a title that has
# both kinds of letters they are left as they are.
CAPITALS = frozenset({
    "ceo", "cfo", "coo", "cto", "cio", "cmo", "cro", "chro", "cpo", "cso", "vp", "svp", "evp", "avp", "rvp",
    "gm", "hr", "qa", "qc", "hvac", "ehs", "seo", "erp", "crm", "bdr", "sdr", "cpa"})  # fmt: skip
ALSO_WORDS = frozenset({
    "it", "pr", "ap", "ar", "pm", "us", "usa", "uk", "ii", "iii", "iv", "r", "d"})  # fmt: skip
SMALL = frozenset({
    "of", "and", "the", "to", "for", "in", "at", "on"})  # fmt: skip
# shortcut: English titles, and only common words; add those a customer's guesses keep asking about.
WORDS = frozenset({
    "account", "accountant", "accounting", "accounts", "administrative", "administrator", "advisor", "analyst",
    "area", "assistant", "associate", "board", "branch", "business", "buyer", "chair", "chairman", "chief",
    "clerk", "commercial", "consultant", "controller", "coordinator", "corporate", "customer", "demand",
    "design", "designer", "developer", "development", "digital", "director", "district", "division",
    "e", "commerce", "editor", "engineer", "engineering", "enterprise", "estimator", "executive", "facilities",
    "field", "finance", "financial", "founder", "fleet", "general", "global", "group", "growth", "head",
    "human", "information", "inside", "intern", "international", "inventory", "junior", "lead", "leader",
    "logistics", "maintenance", "manager", "managing", "market", "marketing", "materials", "mechanic", "member",
    "national", "office", "officer", "operations", "operator", "outside", "owner", "partner", "parts", "people",
    "plant", "president", "principal", "procurement", "product", "production", "program", "project",
    "purchasing", "quality", "recruiter", "region", "regional", "relations", "representative", "research",
    "resources", "revenue", "safety", "sales", "secretary", "senior", "service", "services", "shop", "site",
    "software", "specialist", "staff", "store", "strategic", "strategy", "success", "superintendent",
    "supervisor", "supply", "support", "systems", "talent", "technical", "technician", "technology",
    "territory", "trainer", "training", "treasurer", "vice", "warehouse"})  # fmt: skip
# Only short forms that stand for one thing: a CMO can be a medical officer, and an AVP an associate or an assistant.
SAME_TITLE = {"vice president": "vp", "svp": "senior vp", "evp": "executive vp", "rvp": "regional vp",
              "chief executive officer": "ceo", "chief financial officer": "cfo",
              "chief operating officer": "coo"}  # fmt: skip
LEGAL = {"llc": "LLC", "llp": "LLP", "lp": "LP", "pllc": "PLLC", "usa": "USA", "us": "US", "uk": "UK", "ii": "II",
         "iii": "III", "inc": "Inc", "corp": "Corp", "ltd": "Ltd", "co": "Co"}  # fmt: skip
DOTTED = re.compile(r"\b[A-Za-z](?:\.[A-Za-z])+\b\.?")
WORD = re.compile(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)*\.?")

# shortcut: US and Canadian numbers only; add a country's grouping when a customer sells there.
# How a US or Canadian number may be written, the most used one winning. Any that starts with + and holds a space or a
# bracket is refused by write-back, as a formula a spreadsheet would run.
STYLES = ("({}) {}-{}", "{}-{}-{}", "{}.{}.{}", "{} {} {}", "+1{}{}{}")
EXTENSION = re.compile(r"[\s,;]*(?:extension|ext|x|#)[\s.:]*(\d{1,6})\Z", re.IGNORECASE)
WRITTEN = re.compile(r"[\d\s().+/\u2010-\u2015-]+")
# The groups of digits such a number is written in, without its country code.
GROUPS = ((10,), (3, 7), (6, 4), (3, 3, 4))
AREA = re.compile(r"[2-9]\d\d[2-9]\d{6}")
HOME = frozenset({"united states", "canada", "ca", "puerto rico"})


@dataclass(frozen=True)
class Idea:
    value: str  # "" when only the problem is known, not the answer
    why: str
    sure: bool = True


@dataclass(frozen=True)
class Near:
    """What the CRM says elsewhere about a record: `fill` by what a field holds, how others write the company's name,
    and the countries it is said to be in."""

    fill: Mapping[str, Idea] = field(default_factory=dict)
    names: Sequence[str] = ()
    countries: frozenset[str] = frozenset()


NOWHERE = Near()


def role(obj: str, name: str) -> str:
    """What a field holds, or "" when we have no ideas about it."""
    key = csv_files.squash(re.sub(r"__c\Z", "", name))
    return "phone" if wb.PHONE.search(name.lower()) else ROLES.get(obj, {}).get(key, "")


def squeeze(text: str) -> str:
    return " ".join(text.split())


def one_case(text: str) -> bool:
    """All capitals or none: nobody chose how each word is written."""
    return text.isupper() or text.islower()


def letters(text: str) -> str:
    """What two spellings of one name share."""
    return " ".join(re.sub(r"[\W_]+", " ", text.casefold()).split())


# shortcut: the two countries people shorten most; add a line when a customer's CRM shows another.
COUNTRIES = {"us": "united states", "usa": "united states", "u s": "united states", "u s a": "united states",
             "united states of america": "united states", "uk": "united kingdom", "u k": "united kingdom",
             "great britain": "united kingdom"}  # fmt: skip


def country(value: str) -> str:
    key = letters(value)
    return COUNTRIES.get(key, key)


# --- job titles ------------------------------------------------------------------------------------------------------


def _said(titles: Iterable[str]) -> dict[str, str]:
    """How this business writes each word, from the titles that have both kinds of letters."""
    seen: dict[str, Counter[str]] = defaultdict(Counter)
    for t in titles:
        if not one_case(t):
            for w in WORD.findall(t):
                seen[w.rstrip(".").lower()][w.rstrip(".")] += 1
    return {w: best for w, some in seen.items() for best, n in some.most_common(1) if n > 1 and n * 2 > some.total()}


def written_out(title: str, said: Mapping[str, str]) -> tuple[str, bool]:
    """A title with its short forms written out and its capitals in place, and whether every word was known."""
    text, sure = squeeze(title), True
    plain = one_case(text)

    def undotted(m: re.Match[str]) -> str:
        bare = m[0].replace(".", "")
        return bare if bare.lower() in CAPITALS else m[0]

    def word(m: re.Match[str]) -> str:
        nonlocal sure
        bare = m[0].rstrip(".")
        low = bare.lower()
        if low in SHORT:
            return SHORT[low]
        if low in CAPITALS or (plain and low in ALSO_WORDS):
            return low.upper() if one_case(bare) else m[0]
        if not plain:
            return m[0]
        if low in SMALL:
            return low if m.start() else low.capitalize()
        if low in said:
            return said[low]
        if low in WORDS:
            return low.capitalize()
        sure = False
        return m[0] if bare.isupper() and len(bare) < 4 else low.capitalize()

    return WORD.sub(word, DOTTED.sub(undotted, text)), sure


def _title_key(title: str) -> str:
    """What two ways to write one title share: `VP, Sales`, `Vice President of Sales` and `vp sales`."""
    key = " ".join(w for w in letters(title).split() if w not in ("of", "the", "and"))
    for long, short in SAME_TITLE.items():
        key = re.sub(rf"\b{long}\b", short, key)
    return key


def titles(values: Mapping[str, str]) -> dict[str, Idea]:
    said = _said(values.values())
    out: dict[str, Idea] = {}
    clean = {rid: written_out(v, said) for rid, v in values.items()}
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    for text, sure in clean.values():
        if sure:
            groups[_title_key(text)][text] += 1
    for rid, v in values.items():
        text, sure = clean[rid]
        ranked = groups.get(_title_key(text), Counter()).most_common(2)
        most = ranked[0] if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]) else ("", 0)
        if most[0] and most[0] != text:
            out[rid] = Idea(most[0], f"{most[1]} other record(s) write this title that way")
        elif text != v:
            why = ("stray spaces" if text == squeeze(v) else "capital letters as in your other titles"
                   if text.lower() == squeeze(v).lower() else "short forms written out")  # fmt: skip
            out[rid] = Idea(text, why if sure else f"{why}, but we don't know every word in it", sure)
    return out


# --- company names ---------------------------------------------------------------------------------------------------


def company_name(value: str, near: Near) -> Idea | None:
    """A better way to write a name that is all capitals or all small letters. Only the business's own records make it
    sure: a company may well call itself IBM or eBay."""
    text = squeeze(value)
    if not one_case(text):
        return None
    ways = Counter(w for n in near.names if letters(w := squeeze(n)) == letters(text) and not one_case(w))
    if ways and (len(ranked := ways.most_common(2)) == 1 or ranked[0][1] > ranked[1][1]):
        return Idea(ranked[0][0], f"{ranked[0][1]} other record(s) of this company write it this way")
    if len(text) < 6 or " " not in text:
        return None

    def word(m: re.Match[str]) -> str:
        low = m[0].rstrip(".").lower()
        dot = "." * m[0].endswith(".")
        if low in LEGAL:
            return LEGAL[low] + dot
        if low in SMALL and m.start():
            return low
        if low in CAPITALS or (len(low) < 5 and not re.search(r"[aeiouy]", low)):  # HVAC, JBT
            return m[0].upper()
        return low.capitalize() + dot

    better = WORD.sub(word, text)
    return Idea(better, "the name is all in one kind of letter", False) if better != text else None


# --- phone numbers ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Number:
    digits: str  # without a leading country code of 1
    coded: bool  # it was written with that code
    extension: str
    style: str  # the one it is written in, or ""
    grouped: bool  # written in groups, as such numbers are


def _parsed(value: str) -> Number | None:
    """A US or Canadian number, or None for anything else: another country's, two numbers, or words."""
    text = squeeze(value)
    ext = EXTENSION.search(text)
    main = text[:ext.start()] if ext else text
    if not WRITTEN.fullmatch(main) or "+" in main[1:]:
        return None
    groups = re.findall(r"\d+", main)
    digits = "".join(groups)
    coded = len(digits) == 11 and digits[0] == "1"
    if coded:
        digits, groups = digits[1:], [g for g in (groups[0][1:], *groups[1:]) if g]
    elif main.startswith("+"):
        return None
    if tuple(map(len, groups)) not in GROUPS or not AREA.fullmatch(digits):
        return None
    style = next((s for s in STYLES if _in(s, digits) == main), "")
    return Number(digits, coded, ext[1] if ext else "", style, len(groups) == 3)


def _in(style: str, digits: str) -> str:
    return style.format(digits[:3], digits[3:6], digits[6:])


def house_style(values: Iterable[str]) -> str:
    """The way this business writes most of its numbers."""
    used = Counter(n.style for v in values if (n := _parsed(v)) and n.style)
    return max(STYLES, key=lambda s: used[s])  # the first of them when none is ahead


def phone(value: str, style: str, countries: frozenset[str]) -> Idea | None:
    """The same number in the house style, digit for digit. A number that can't be right is only pointed out."""
    text, n = squeeze(value), _parsed(value)
    abroad = bool(countries) and not countries <= HOME
    if n is None:
        digits = re.sub(r"\D", "", text)
        if WRITTEN.fullmatch(text) and digits and "+" not in text and not abroad and (
                len(digits) < 10 or len(set(digits)) == 1):  # fmt: skip
            return Idea("", f"{len(digits)} digits, so it can't be a whole number: type the right number in change_to"
                        if len(digits) < 10 else "one digit over and over: type the right number in change_to")
        return None
    if abroad and not n.coded:  # ten digits are a whole number in Mexico too
        return None
    coded = style == STYLES[-1]
    if (n.extension and coded) or (n.coded and not coded):
        return None  # it can't be written there with its extension; and a country code that was typed is kept
    better = _in(style, n.digits) + (f" x{n.extension}" if n.extension else "")
    if better == value:
        return None
    if coded and not n.coded and not n.grouped and not countries:
        return Idea(better, "ten digits and no country: is it a US or Canadian number?", False)
    return Idea(better, "the same number, written like most of yours")


def unsettled(obj: str, fields: Iterable[str], rows: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The records with a field that other records could help with: an empty one, a name all in one kind of letter, or a
    phone number."""
    mine = [(n, what) for n in fields if (what := role(obj, n)) in HELPED]

    def asks(what: str, value: object) -> bool:
        blank = value in (None, "")
        return not blank if what == "phone" else blank or (what == "name" and one_case(str(value)))

    return [rid for rid, row in rows.items() if any(asks(what, row.get(n)) for n, what in mine)]


# --- empty fields ----------------------------------------------------------------------------------------------------


def _agreed(values: Iterable[str]) -> tuple[str, int]:
    """The one thing several records say, in its most used spelling, and how many say it; "" when they differ."""
    ways = Counter(squeeze(v) for v in values if v.strip() and not says_no(v))
    if len({letters(w) for w in ways}) != 1:
        return "", 0
    return max(ways, key=lambda w: (not one_case(w), ways[w], w)), ways.total()


def by_role(obj: str, row: Mapping[str, Any]) -> dict[str, str]:
    """A record's values by what they hold, the first field that holds it winning."""
    out: dict[str, str] = {}
    for name, v in row.items():
        if (what := role(obj, name)) and v not in (None, ""):
            out.setdefault(what, str(v))
    return out


def of_people(own: Mapping[str, str], people: Sequence[Mapping[str, str]], taken: Collection[str | None]) -> Near:
    """What its people say about a company. `taken` holds the companies' websites: one that another company has is
    no idea for this one. Two people make it sure, and where they are is only ever a guess."""
    each: dict[str, dict[str, str]] = {}  # a person once, however many records they have
    for n, p in enumerate(people):
        key = p.get("email", "").lower() or f"#{n}"
        each[key] = {**p, **each.get(key, {})}
    one = list(each.values())
    fill: dict[str, Idea] = {}
    name, n = _agreed(p.get("name", "") for p in one)
    if name:
        fill["name"] = Idea(name, f"{n} of its contacts name it so", n > 1)
    sites = Counter(s for p in one if (s := dedupe.base_domain(p.get("email", ""))))
    if len(sites) == 1 and (site := next(iter(sites))) not in taken:
        fill["site"] = Idea(site, f"{sites[site]} of its contacts have an address there", sites[site] > 1)
    for what in PLACES:
        said, n = _agreed(p.get(what, "") for p in one)
        if said:
            fill[what] = Idea(said, f"{n} of its contacts are there", False)
    written = [p["name"] for p in people if p.get("name")]
    return Near(fill, written, frozenset({country(own["country"])} if own.get("country") else ()))


def of_company(own: Mapping[str, str], company: Mapping[str, str], also: str = "") -> Near:
    """What a person's company says about them. Which company it is, is a fact; where they are is a guess. `also` is the
    country on the company record they are at, when that is to be merged into `company`."""
    fill = {what: Idea(squeeze(company[what]), "their company is there", False) for what in PLACES
            if company.get(what, "").strip()}  # fmt: skip
    if name := squeeze(company.get("name", "")):
        better = company_name(name, NOWHERE)
        fill["name"] = Idea(better.value if better else name, "the company this contact is linked to",
                            not one_case(name))  # fmt: skip
    return Near(fill, [name] if name else [], frozenset(
        country(x) for x in (own.get("country"), company.get("country"), also) if x))  # fmt: skip


# --- all of it -------------------------------------------------------------------------------------------------------


def ideas(obj: str, name: str, values: Mapping[str, str], blank: Iterable[str],
          near: Mapping[str, Near]) -> dict[str, Idea]:  # fmt: skip
    """By record id, what one field should say: for the records that have a value, and for those where it is `blank`."""
    what = role(obj, name)
    values = {rid: v for rid, v in values.items() if v.strip() and not says_no(v)}
    out: dict[str, Idea] = {}
    if what == "title":
        out = titles(values)
    elif what == "phone":
        style = house_style(values.values())
        out = {rid: x for rid, v in values.items() if (x := phone(v, style, near.get(rid, NOWHERE).countries))}
    elif what == "name":
        out = {rid: x for rid, v in values.items() if (x := company_name(v, near.get(rid, NOWHERE)))}
    out |= {rid: x for rid in blank if (x := near.get(rid, NOWHERE).fill.get(what))}
    return {rid: x for rid, x in out.items() if writable(x.value)}


def writable(value: str) -> bool:
    """Whether write-back would take it: nothing a spreadsheet would run, and not too long. "" is no value to write."""
    return (not value.startswith(wb.FORMULA_START) or wb.number(value) is not None) and len(value) <= wb.MAX_TEXT
