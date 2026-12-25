"""Which rows of a CSV file the CRM already has, and which are new (docs/designs/19-csv-to-crm.md).

Each company, person and deal in the files is held against every record of its kind, read from the CRM now, and against
the rows before it, by the rules the cleanup finds duplicates with (`twins`, `quality.dedupe`). It gets one answer:

    add     nothing looks like it
    fill    one record is clearly the same: only its empty fields are filled
    same    it says what another row or record already says
    check   it may be the same as another, or more than one fits: nothing is sent until a person picks
    skip    it can't be loaded, with why

A "leave me alone" anywhere in the files is carried by every record of that person this load touches. Nothing here
sends.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import Client
from gtm_stack.crm import csv_files, person_ids
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm.csv_files import EMPTY, Row, squash
from gtm_stack.crm_writeback import cleanup, csv_clean, twins
from gtm_stack.quality import dedupe

NEAR = 5  # records shown beside a row that needs an answer
NEW = "+"  # starts the id of a record this load adds, before the CRM gives it one
ANSWERS = ("add", "fill", "same", "check", "skip")
MANY = 500  # of the records alike in one way, how many a row is held against: a phone number a whole office shares
NOES = ("email_opt_out", "do_not_call")
# The CRM's own yes or no fields for them, by the headers the import reads as such (`HasOptedOutOfEmail`).
NO_FIELDS = {kind: {squash(h) for h in fieldmap.DEFAULTS["csv"][kind]} for kind in NOES}
ABOUT = {"email_opt_out": re.compile(r"mail|contact|optout|optedout|subscri"),
         "do_not_call": re.compile(r"call|phone|contact|dnc")}  # fmt: skip
NO_IN_WORDS = {"email_opt_out": "email", "do_not_call": "calls"}


@dataclass(frozen=True)
class Record:
    """One record of the CRM as a load needs it, and the company it is at."""

    values: Mapping[str, str]
    company: str = ""


@dataclass(frozen=True)
class Stage:
    names: tuple[str, ...]  # what a file may call it
    pipeline: str
    values: Mapping[str, str]  # the fields that put a deal in it
    state: str  # open, won or lost


@dataclass(frozen=True)
class New:
    """A record to add. `item` names it in the plan and the journal."""

    item: str
    values: Mapping[str, str]
    company: str = ""  # its company's id in the CRM


@dataclass(frozen=True)
class Told:
    """What the CRM said of one new record: its id, or why not."""

    id: str | None
    code: str | None = None


class Loader(wb.Adapter, Protocol):
    """What a CRM's adapter needs beside the write-back's own calls. `adds` names the write that adds each kind."""

    adds: Mapping[str, str]

    def fields(self, client: Client, obj: str) -> dict[str, bool]: ...

    def everyone(self, client: Client, obj: str, names: Sequence[str]) -> dict[str, Record]:
        """Every record of a kind, with the named fields that hold something."""
        ...

    def stages(self, client: Client) -> list[Stage]: ...

    def create(self, client: Client, obj: str, rows: Sequence[New],
               fields: Mapping[str, wb.Field]) -> dict[str, Told]:  # fmt: skip
        """Add records and return what was said of each. One missing from the answer may or may not be there. Raises
        `CallFailed` when the whole call was refused, `wb.Unknown` when it may have landed."""
        ...


LOADERS: dict[str, Loader] = {}


# --- the columns ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    """A value a file may hold, and the CRM's field for it. `detail` is a way to reach a person: it is written over an
    empty field of a record that is there only when the approver ticks that."""

    name: str
    fields: Mapping[str, str]  # by CRM
    detail: bool = False
    headers: tuple[str, ...] = ()  # squashed, when the import itself doesn't read it


def _column(name: str, hubspot: str, salesforce: str, *headers: str, detail: bool = False) -> Column:
    return Column(name, {"hubspot": hubspot, "salesforce": salesforce}, detail, headers)


COLUMNS: dict[str, tuple[Column, ...]] = {
    "accounts": (
        _column("name", "name", "Name"), _column("website", "domain", "Website"),
        _column("industry", "industry", "Industry"), _column("employees", "numberofemployees", "NumberOfEmployees"),
        _column("country", "country", "BillingCountry")),
    "contacts": (
        _column("first name", "firstname", "FirstName", "firstname"),
        _column("last name", "lastname", "LastName", "lastname"),
        _column("job title", "jobtitle", "Title"), _column("email", "email", "Email", detail=True),
        _column("phone", "phone", "Phone", "phone", "phonenumber", "workphone", "directphone", "directline",
                "businessphone", "contactphone", "telephone", "phone1", detail=True),
        _column("mobile", "mobilephone", "MobilePhone", "mobile", "mobilephone", "mobilenumber", "mobilephonenumber",
                "cell", "cellphone", "cellnumber", detail=True)),
    "opportunities": (
        _column("name", "dealname", "Name"), _column("amount", "amount", "Amount"),
        _column("currency", "deal_currency_code", "CurrencyIsoCode"), _column("close date", "closedate", "CloseDate")),
}  # fmt: skip
# What a CRM refuses a record without.
NEEDS = {("salesforce", "accounts"): ("name",), ("hubspot", "accounts"): ("name",),
         ("salesforce", "contacts"): ("last name",), ("hubspot", "contacts"): (),
         ("salesforce", "opportunities"): ("name", "close date"), ("hubspot", "opportunities"): ("name",)}  # fmt: skip
FROM_BOOK = {"name": "name", "website": "domain", "industry": "industry", "employees": "employees", "country": "region"}
CODE = re.compile(r"\b([A-Z]{3})\b")
SIGNS = {"€": "EUR", "£": "GBP", "¥": "JPY"}  # a dollar sign may be any of a dozen dollars, so it says nothing
PHONE = re.compile(r"\+?[\d\s().x/,;-]*(ext\.?\s*\d+)?", re.IGNORECASE)
LOOKS = twins.LOOKS | {("salesforce", "opportunities"): twins.Look(
    named=("Name",), amount=("Amount",), currency=("CurrencyIsoCode",), closes=("CloseDate",), stage=("StageName",),
    closed=("IsClosed",), won=("IsWon",), company=("AccountId",))}  # fmt: skip


# --- the CRM -------------------------------------------------------------------------------------------------------


@dataclass
class Firm:
    id: str
    name: str
    base: str  # its website's registrable domain, "" for none
    full: int = 0


class Known:
    """Every record there is, by what a row can be recognized by. A record this load adds is put in as it is decided."""

    def __init__(self, crm_name: str) -> None:
        self.crm = crm_name
        self.firms: dict[str, Firm] = {}
        self.bases: dict[str, list[Firm]] = defaultdict(list)
        self.labels: dict[str, list[Firm]] = defaultdict(list)
        self.names: dict[str, list[Firm]] = defaultdict(list)
        self.one: dict[str, str] = {}  # a copy of a company -> the copy that stands for them all
        self.ones: dict[str, dict[tuple[str, ...], list[twins.One]]] = {
            "contacts": defaultdict(list), "opportunities": defaultdict(list)}  # fmt: skip

    @classmethod
    def of(cls, crm_name: str, found: Mapping[str, Mapping[str, Record]]) -> Known:
        known = cls(crm_name)
        name, site = (c.fields[crm_name] for c in COLUMNS["accounts"][:2])
        firms = [Firm(i, r.values.get(name, ""), _base(r.values.get(site)), len(r.values))
                 for i, r in found["accounts"].items()]  # fmt: skip
        for f in sorted(firms, key=lambda f: (-f.full, len(f.id), f.id)):
            known.add_firm(f)
        for obj in ("contacts", "leads", "opportunities"):
            for i, r in found.get(obj, {}).items():
                known.add(obj, known.read(obj, i, r.values, r.company))
        return known

    def add_firm(self, f: Firm) -> None:
        self.firms[f.id] = f
        same, unsure = self.firm(f.name, f.base) if f.base else ([], "")
        self.one[f.id] = self.one[same[0].id] if same and not unsure else f.id
        if f.base:
            self.bases[f.base].append(f)
            word = dedupe.split_name(f.name)[0]
            kin = [(dedupe.split_name(k.name)[1], k.id) for k in self.bases[f.base]
                   if word and dedupe.split_name(k.name)[0] == word]  # fmt: skip
            if len({form for form, _ in kin} - {""}) > 1:  # Inc and LLC: only those of one form are copies
                self.one |= {i: next(j for other, j in kin if other == form) for form, i in kin}
            self.labels[f.base.split(".")[0]].append(f)
        if key := dedupe.split_name(f.name)[0]:
            self.names[key].append(f)

    def firm(self, name: str, base: str) -> tuple[list[Firm], str]:
        """The companies a name and a website may be, and why that is not sure ("" when it is)."""
        word, form = dedupe.split_name(name)
        here = self.bases.get(base, []) if base else []
        if same := [f for f in here if word and dedupe.same_name(name, f.name)]:
            forms = {other for f in here for w, other in [dedupe.split_name(f.name)] if w == word} | {form}
            if len(forms - {""}) < 2:
                return same, ""
            exact = [f for f in same if form and dedupe.split_name(f.name)[1] == form]
            return exact or same, "" if exact else "same website and name, but the legal forms differ"
        if here:
            alone = not word and len({dedupe.split_name(f.name)[0] for f in here} - {""}) == 1
            return here, "" if alone else "same website, but another name"
        if named := [f for f in self.names.get(word, []) if word and dedupe.same_name(name, f.name)]:
            both = base and all(f.base for f in named)
            return named, "same name, but another website" if both else "same name, but no website to tell them by"
        near = [f for f in self.labels.get(base.split(".")[0], []) if base and dedupe.typo(name, f.name)]
        return near, "almost the same name and website" if near else ""

    def place(self, i: str) -> str:
        """One id for all the copies of a company."""
        return self.one.get(i, i)

    def named(self, i: str) -> str:
        return self.firms[i].name if i in self.firms else ""

    def read(self, obj: str, i: str, values: Mapping[str, str], company: str) -> twins.One:
        """A record, or a row with the values it would have, as the matching needs it."""
        look = LOOKS[self.crm, obj]
        make = twins._deal_of if obj == "opportunities" else twins._person_of
        values = {n: v for n, v in values.items() if n not in look.company}  # `company` says it, for a row as well
        return make(i, values, look, company, lambda at: (self.place(at), self.named(at)), obj)

    def add(self, obj: str, x: twins.One) -> None:
        index = self.ones["opportunities" if obj == "opportunities" else "contacts"]
        for k in self._keys(obj, x):
            index[k].append(x)

    @staticmethod
    def _keys(obj: str, x: twins.One) -> list[tuple[str, ...]]:
        name = twins.plain(x.name)
        if obj == "opportunities":
            # Without the currency: a row, or a CRM that counts in one, may not say it.
            terms = [("terms", name, x.terms[0], x.terms[2])] * bool(name)
            return terms + [("at", name, x.company)] * bool(name and x.company)
        return [*(("email", e) for e in sorted(x.emails)), *(("phone", name, p) for p in sorted(x.phones) if name),
                *([("at", name, x.company)] if " " in name and x.company else [])]  # fmt: skip

    def near(self, obj: str, x: twins.One, employer: str = "") -> list[tuple[twins.One, str]]:
        """The records a row may be, the surest first, each with why it is not sure ("" when it is). `employer` is the
        company's name: a Salesforce lead has nothing else to go by."""
        index, seen, out = self.ones[obj], set[str](), []
        keys, typed = self._keys(obj, x), f"named {dedupe.split_name(employer)[0]}" if employer else ""
        if obj == "contacts" and typed and " " in (name := twins.plain(x.name)):
            keys.append(("at", name, typed))
        for k in keys:
            for other in index.get(k, ())[:MANY]:
                if other.id not in seen and other.id != x.id:
                    seen.add(other.id)
                    if typed and other.company == typed:  # a company's name typed on a person, linked to none
                        other = _with(other, company=x.company)
                    why = _deal(other, x) if obj == "opportunities" else _person(other, x)
                    if why is not None:
                        out.append((other, why))
        return sorted(out, key=lambda f: bool(f[1]))


def _with(one: twins.One, **other: Any) -> twins.One:
    return twins.One(**{**vars(one), **other})


def _base(site: object) -> str:
    return dedupe.base_domain(crm.own_site(site)) or ""


def _person(there: twins.One, x: twins.One) -> str | None:
    if there.id.startswith("00Q"):  # a lead is another kind of record: it can't be filled as a contact
        return "already in Salesforce as a lead"
    found = twins._person(there, x)
    return None if found is None else "" if found.safe else found.why


def _deal(there: twins.One, x: twins.One) -> str | None:
    if there.company and x.company and there.company != x.company:
        return None  # two customers can buy the same thing on the same day
    quiet = bool(x.terms[0] and x.terms[1] and not there.terms[1])
    if not (there.terms[1] and x.terms[1]):  # one says no currency
        there, x = (_with(o, terms=(o.terms[0], "", o.terms[2])) for o in (there, x))
    exact = (there.state, there.terms, twins.plain(there.stage)) == (x.state, x.terms, twins.plain(x.stage))
    if exact and quiet:
        return "same name, amount and close date, but your CRM doesn't say which currency it is in"
    if exact and x.company and there.company and x.terms[0] and x.terms[2] and not there.id.startswith(NEW):
        return ""  # a won deal too: a file loaded twice is not two sales
    found = twins._deal(there, x)
    if found is None and "open" not in (there.state, x.state) and _close(there.terms[2], x.terms[2]) and (
            not there.id.startswith(NEW)):  # fmt: skip
        return "same name at one company, and both closed in one week: may be one deal, corrected in the file"
    if found and bool(there.company) != bool(x.company):
        return "same name, amount and close date, but one is at no company" if exact else found.why
    return None if found is None else "" if found.safe else found.why


def _close(a: str, b: str) -> bool:
    try:
        return abs(date.fromisoformat(a) - date.fromisoformat(b)) < timedelta(days=7)
    except ValueError:  # a day nobody gave
        return True


@dataclass
class World:
    """What was read from the CRM for one load."""

    crm: str
    schema: Mapping[str, Mapping[str, wb.Field]]
    found: Mapping[str, Mapping[str, Record]]
    stages: Sequence[Stage]
    known: Known


def names_for(loader: Loader, client: Client, obj: str) -> tuple[list[str], dict[str, wb.Field]]:
    """The fields of one kind to read, and those a load may write."""
    there = loader.fields(client, obj)
    look = LOOKS.get((loader.crm, obj), twins.Look())
    mine = [c.fields[loader.crm] for c in COLUMNS.get(obj, ())]
    noes = [n for n in sorted(there) if cleanup.about_consent(n)][:twins.MAX_NOES]
    if obj == "opportunities":
        mine += ["dealstage", "pipeline"] if loader.crm == "hubspot" else ["StageName"]
    names = [n for n in dict.fromkeys([*mine, *look.names(), *noes]) if n in there]
    can = [n for n in dict.fromkeys([*mine, *(n for n in noes if kinds_of(n))]) if there.get(n)]
    return names, loader.schema(client, obj, can) if obj != "leads" else {}


def whole(text: str) -> str:
    """A value as a file can hold it: a CRM may give half of an emoji, cut off at the end of a field."""
    return text if text.isascii() else text.encode("utf-8", "replace").decode("utf-8")


def read_world(loader: Loader, client: Client, kinds: Sequence[str] = wb.OBJECTS) -> World:
    """Every record of `kinds`, and what may be written. Companies are always read: people and deals are at them."""
    found: dict[str, dict[str, Record]] = {}
    schema: dict[str, dict[str, wb.Field]] = {}
    also = ("leads",) if loader.crm == "salesforce" and "contacts" in kinds else ()
    for obj in dict.fromkeys(("accounts", *kinds, *also)):
        names, schema[obj] = names_for(loader, client, obj)
        found[obj] = {i: Record({n: whole(v) for n, v in r.values.items()}, r.company)
                      for i, r in loader.everyone(client, obj, names).items()}  # fmt: skip
    stages = loader.stages(client) if "opportunities" in kinds else []
    return World(loader.crm, schema, found, stages, Known.of(loader.crm, found))


# --- "leave me alone" ----------------------------------------------------------------------------------------------


def kinds_of(name: str) -> set[str]:
    """What a yes in this yes or no field means, by our own words for it."""
    key = squash(re.sub(r"__c\Z", "", name))
    return {kind for kind, keys in NO_FIELDS.items() if key in keys}


def yes_in(f: wb.Field) -> str | None:
    """How a yes or no field takes a yes: some are a list with two choices."""
    if f.kind == "bool":
        return "true"
    return next((o for o in sorted(f.options) if squash(o) in ("true", "yes")), None)


def told(values: Mapping[str, str]) -> set[str]:
    """What a record of the CRM already says no to."""
    said = [squash(n) for n, v in values.items() if cleanup.asks(n, v)]
    return {kind for kind in NOES if any(ABOUT[kind].search(n) for n in said)}


def refusals(r: Row) -> set[str]:
    """What a row says no to. A no in any other words means both."""
    out = {kind for kind in NOES if r.said_no(kind)}
    known = {i for kind in NOES for i in r.file.columns.get(kind, ())}
    if any(csv_clean.is_no(r, i, v) for i, v in enumerate(r.cells) if i not in known and v.strip()):
        return set(NOES)
    return out


def _phones(r: Row) -> dict[str, str]:
    return {c.name: csv_clean.named(r, c.headers) for c in COLUMNS["contacts"] if c.name in ("phone", "mobile")}


def _among(mail: str, hashes: Collection[str]) -> bool:
    """Whether an address, as it is or without its +tag, is one of these."""
    name, _, at = mail.lower().partition("@")
    return any(hashlib.sha256(a.encode()).hexdigest() in hashes for a in (mail.lower(), f"{name.split('+')[0]}@{at}"))


def _no_one(r: Row) -> bool:
    """Whether a row says nothing at all about a person."""
    said = [*csv_clean.person(r), r.get("role") or "", *_phones(r).values(), *csv_files.email_cells(r)]
    return not any(c.strip() for c in said)


# --- the rows ------------------------------------------------------------------------------------------------------


@dataclass
class Item:
    """One company, person or deal of the files, and what a load does with it."""

    object: str
    key: str  # the first row it is in
    name: str
    rows: list[str]
    values: dict[str, str] = field(default_factory=dict)
    about: str = ""
    answer: str = "skip"
    why: str = ""
    id: str = ""  # the record it is, or `+` and its key when it is added
    company: str = ""  # its company's id, or `+` and that one's key
    employer: str = ""  # its company's name
    seen: list[str] = field(default_factory=list)  # the records it was held against: a person has seen these
    notes: list[str] = field(default_factory=list)  # values that are not loaded, with why
    noes: set[str] = field(default_factory=set)
    near: list[tuple[str, str, str]] = field(default_factory=list)  # id, name and what is known of each it may be
    flags: dict[str, str] = field(default_factory=dict)  # a deal's state, in the CRM's own fields
    mail: str = ""  # the domain a company's people write from, when the files give it no website
    marks: list[str] = field(default_factory=list)  # what each of its rows says, to know them again in a later load


@dataclass(frozen=True)
class Pick:
    """A person's answer about a row that needed one. A row of the files is named by its id here, then its code."""

    decision: str  # same or new
    id: str = ""
    shown: frozenset[str] = frozenset()  # the records it was given about: "new" says nothing of any other


Picks = Mapping[tuple[str, str, str], Pick]  # by kind, row, and the code of what the row said then
Value = tuple[str | None, str]


def code(x: Item) -> str:
    """What a row says, in short. An answer counts only for the same words: next month's file has a row 2 too."""
    return f"k{x.marks[0]}"  # a letter first, so a spreadsheet never takes it for a number


def value(name: str, raw: str, f: wb.Field) -> Value:
    """A cell as the CRM takes it, or None and why it is not loaded."""
    raw = " ".join(raw.split())
    if name == "website":
        return (site, "") if (site := crm.own_site(raw)) else (None, "not a website of its own")
    if name == "employees" and not re.fullmatch(r"\d{1,3}(,\d{3})+|\d+(\.0)?", raw):
        return None, "a range or not a number"
    if name in ("phone", "mobile"):
        if not (PHONE.fullmatch(raw) and person_ids.phone_keys(raw)):
            return None, "not a phone number"
        return raw, ""
    if name == "email":
        raw = raw.lower()
    if name in ("amount", "employees"):
        raw = csv_files.money(raw)
    if f.kind == "option":
        raw = next((o for o in sorted(f.options) if squash(o) == squash(raw)), raw)
    try:
        return wb.check_value(raw, f), ""
    except ValueError as err:
        return None, str(err)


def alike(name: str, a: str, b: str) -> bool:
    """Whether two values of a column say the same."""
    if name in ("phone", "mobile"):
        return bool(person_ids.phone_keys(a) & person_ids.phone_keys(b))
    if name == "website":
        return crm.own_site(a) == crm.own_site(b)
    if name == "close date":
        return a[:10] == b[:10]
    return (wb.number(a) or a.casefold().strip()) == (wb.number(b) or b.casefold().strip())


class Sorter:
    """The files against the CRM."""

    def __init__(self, world: World, book: csv_files.Book, rows: Sequence[Row], stages: Mapping[str, str],
                 picks: Picks, currency: str = "",
                 loaded: Mapping[str, Sequence[str]] | None = None, stopped: Collection[str] = (),
                 erased: Collection[str] = ()) -> None:  # fmt: skip
        """`loaded`: the records earlier loads added, by the mark of the row each came from. `stopped`, `erased`: the
        address hashes of those who told us to stop writing to them, and to erase them."""
        self.w, self.known, self.book, self.rows = world, world.known, book, rows
        self.renamed, self.picks, self.currency = stages, picks, currency
        self.loaded, self.stopped, self.erased = loaded or {}, stopped, erased
        self.ours = {i for some in self.loaded.values() for i in some}
        self.met: set[str] = set()  # those a row of these files was found to be
        self.items: list[Item] = []
        self.adding: dict[tuple[str, str], Item] = {}  # by kind, and the id each has until the CRM gives it one
        self.at: dict[str, Item] = {}  # each company of the files
        self.quiet: dict[str, set[str]] = defaultdict(set)  # address -> what someone with it said no to
        self.used: set[tuple[str, str, str]] = set()  # the picks that still answer something

    def run(self) -> list[Item]:
        self._companies()
        people = [r for r in self.rows if "contacts" in r.file.has]
        said = {r.here: refusals(r) for r in people}
        for r in people:
            if mail := csv_files.first_email(r):
                self.quiet[mail.lower()] |= said[r.here]
                if _among(mail, self.stopped):
                    self.quiet[mail.lower()].add("email_opt_out")
        for r in people:
            self._person(r, said[r.here])
        for r in self.rows:
            if csv_clean.is_deal(r) and not r.listed:
                self._deal(r)
        self._look_again()
        self._leave_alone()
        return self.items

    # --- what each kind is ---

    def _companies(self) -> None:
        rows: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            if r.listed and not r.account:
                self.items.append(Item("accounts", r.here, "", [r.here], why="no name and no website"))
            elif not r.account and _no_one(r) and not csv_clean.is_deal(r) and (r.company() or r.site()):
                self.items.append(Item("accounts", r.here, r.company() or "", [r.here], noes=refusals(r),
                                       why="more than one company in the files fits: give its website"))  # fmt: skip
            elif r.account in self.book.companies and (
                    r.listed or r.account not in rows or (_no_one(r) and not csv_clean.is_deal(r))):  # fmt: skip
                first = rows[r.account][0] if rows[r.account] else r
                if first is not r and not dedupe.same_name(first.company(), r.company()):
                    self.items.append(Item("accounts", r.here, r.company() or "", [r.here],
                                           why=f"its record id is also on {first.here}, another company"))  # fmt: skip
                else:
                    rows[r.account].append(r)
        noes: dict[str, set[str]] = defaultdict(set)
        for r in self.rows:  # a no on a row with no person in it is the company's
            if r.account and (r.listed or _no_one(r)):
                noes[r.account] |= refusals(r)
        for key, c in self.book.companies.items():
            x = self.at[key] = self._company(c, rows[key], noes[key])
            self.items.append(x)

    def _company(self, c: csv_files.Company, mine: Sequence[Row], noes: set[str]) -> Item:
        said = {col: str(c.values.get(f) or next((v for r in mine if (v := r.get(f))), ""))
                for col, f in FROM_BOOK.items()}  # fmt: skip
        name = said["name"] = " ".join(said["name"].split())
        x = Item("accounts", mine[0].here, name, [r.here for r in mine], noes=set(noes))
        self._fill(x, {col: v for col, v in said.items() if v})
        if c.mail and not said["website"]:
            x.notes.append(f"website: not in the file; its people write from {c.mail}")
        x.mail = _base(c.mail)
        base = _base(said["website"]) or x.mail
        x.about = "; ".join(v for v in (said["website"] or c.mail, said["country"]) if v)
        found, why = self.known.firm(name, base)
        self._mark(x)
        if self._loaded(x):
            pass
        elif found and not why:
            # Copies the CRM has of one company: people are linked to the fullest, and no copy is filled.
            x.id = self.known.place(found[0].id)
            x.answer = "fill" if len(found) == 1 else "same"
            x.why = "" if len(found) == 1 else f"your CRM has this company {len(found)} times: clean those up first"
        elif x.noes and not self._marks("accounts"):  # before its people are looked at: they would be linked to nobody
            x.why = "asks to be left alone, and your CRM has no field we can mark for that on a company"
            return x
        self._decide(x, [(f.id, f.name, f.base, why) for f in found])
        if x.answer == "add":
            self.known.add_firm(Firm(x.id, name, base, -1))
        return x

    def _marks(self, obj: str) -> dict[str, tuple[str, str]]:
        """The CRM's field for each kind of "leave me alone", where it has one we may write, and its word for yes."""
        fields = [(n, yes) for n, f in self.w.schema[obj].items() if kinds_of(n) and (yes := yes_in(f))]
        # A field about emails alone says more exactly what was asked than one about any contact.
        return {kind: x for x in sorted(fields, key=lambda x: -len(kinds_of(x[0]))) for kind in kinds_of(x[0])}

    def _company_of(self, x: Item, r: Row) -> str | None:
        """Where a person or a deal is, or None when that has to be settled first."""
        at = self.at.get(r.account)
        if at is None:
            if r.account or r.company() or r.site():
                x.answer, x.why = "check", "its company can't be told: several fit, or the file gives only an id"
                return None
            return ""
        if at.answer == "check":
            x.answer, x.why = "check", f"its company needs an answer first ({at.name or at.key})"
            return None
        if at.answer == "skip" and at.name:
            x.answer, x.why = "skip", f"its company is not loaded ({at.why})"
            return None
        if at.answer == "skip":
            x.notes.append("company: the file gives it no name, so none is linked")
        return self.known.place(at.id)

    def _person(self, r: Row, noes: set[str]) -> None:
        if _no_one(r) and (r.account or r.company() or r.site() or csv_clean.is_deal(r)):
            return  # the row is about its company or its deal
        name, mail = csv_clean.person(r)
        x = Item("contacts", r.here, name or mail, [r.here], noes=set(noes))
        first, last = csv_clean.named(r, ("firstname",)), csv_clean.named(r, ("lastname",))
        if not (first or last) and name != mail:
            first, _, last = name.rpartition(" ")
        cells = {"first name": first, "last name": last, "email": mail, "job title": r.get("role") or "", **_phones(r)}
        cells = {n: v for n, v in cells.items() if v}
        if not mail and any(c.strip() and c.strip().lower() not in EMPTY for c in csv_files.email_cells(r)):
            x.notes.append("email: not an address that can be read for sure")
        self._fill(x, cells)
        employer = x.employer = r.company() or ""
        x.about = "; ".join(filter(None, [mail, cells.get("job title"), f"at {employer}" if employer else ""]))
        self.items.append(x)
        if not name and not mail:
            x.why = "no name and no address"
            return
        if _among(mail, self.erased):
            x.why = "asked to be erased: take them out of your file too"
            return
        if (at := self._company_of(x, r)) is None:
            return
        x.company, x.noes = at, x.noes | self.quiet.get(mail.lower(), set())
        if r.account in self.at:
            x.noes |= self.at[r.account].noes
        one = self.known.read("contacts", NEW + x.key, self._as_read(x, name), at)
        self._sort(x, one, r)

    def _deal(self, r: Row) -> None:
        name = csv_clean.named(r, csv_clean.DEAL_NAMES)
        x = Item("opportunities", r.here, name, [r.here])
        self.items.append(x)
        stage, _ = csv_files.outcome(r, self.renamed)
        amount, day = r.get("amount") or "", r.date("closed_at") or ""
        money = r.get("currency") or next(iter(CODE.findall(amount)), "") or next(
            (code for sign, code in SIGNS.items() if sign in amount), "")  # fmt: skip
        x.about = "; ".join(filter(None, [f"at {r.company()}" if r.company() else "", amount, stage, day[:10]]))
        if not name:
            x.why = "no name"
            return
        there = self._stage(r, stage)
        if there is None:
            x.why = "no stage" if not stage else (
                f"your CRM has no deal stage {stage!r}: rename it under [csv.stages] in a mapping file")  # fmt: skip
            return
        cells = {"name": name, "amount": amount, "currency": money.upper(), "close date": day}
        field_ = {c.name: c.fields[self.w.crm] for c in COLUMNS["opportunities"]}["currency"]
        if money and field_ not in self.w.schema["opportunities"]:
            if money.upper() != self.currency.upper():
                x.why = (f"its amount is in {money.upper()}, and your CRM has no field for that: say which currency it "
                         "counts in (--currency USD), and rows in that one are loaded")  # fmt: skip
                return
            del cells["currency"]
        self._fill(x, {n: v for n, v in cells.items() if v})
        if cells.get("currency") and field_ not in x.values:
            x.why = f"its amount is in {money.upper()}, which is not a currency your CRM uses"
            return
        x.values |= there.values
        if (at := self._company_of(x, r)) is None:
            return
        x.company = at
        closed, won = ("true" if yes else "false" for yes in (there.state != "open", there.state == "won"))
        x.flags = {"hs_is_closed": closed, "IsClosed": closed, "hs_is_closed_won": won, "IsWon": won}
        self._sort(x, self.known.read("opportunities", NEW + x.key, {**x.values, **x.flags}, at), r)

    def _stage(self, r: Row, named: str) -> Stage | None:
        """The stage a deal's row names, in the pipeline it names, or else in the first that has it."""
        inside = re.search(r"\(([^()]*)\)$", r.get("stage") or "")
        pipeline = squash(csv_clean.named(r, ("pipeline", "dealpipeline")) or (inside[1] if inside else ""))
        some = [s for s in self.w.stages if squash(named) and squash(named) in map(squash, s.names)]
        return next((s for s in some if squash(s.pipeline) == pipeline), some[0] if some else None)

    def _as_read(self, x: Item, name: str) -> dict[str, str]:
        """A person's row as the CRM would show it. Its phone numbers count even when they are not loaded."""
        return {**x.values, "Name": name} if self.w.crm == "salesforce" else dict(x.values)

    def _fill(self, x: Item, cells: Mapping[str, str]) -> None:
        for c in COLUMNS[x.object]:
            if raw := cells.get(c.name):
                f = self.w.schema[x.object].get(c.fields[self.w.crm])
                if c.name == "close date" and self.w.crm == "salesforce":
                    raw = raw[:10]  # a day, with no time
                got, why = value(c.name, raw, f) if f else (None, "your CRM doesn't let us write it")
                if got is None:
                    x.notes.append(f"{c.name}: {why}")
                else:
                    x.values[c.fields[self.w.crm]] = got

    # --- the answer ---

    def _mark(self, x: Item, r: Row | None = None) -> None:
        """Note what a row says, before anything is decided about it."""
        at = self.at.get(r.account) if r else None
        where = [at.name, at.about] if at else [x.employer]
        said = json.dumps([x.object, x.name, x.about, x.mail, where, sorted(x.values.items())])
        x.marks = [hashlib.sha256(said.encode()).hexdigest()[:16]]

    def _loaded(self, x: Item) -> bool:
        """Whether an earlier load added this very row: then it is that record, whatever has changed there since."""
        there = [i for i in self.loaded.get(x.marks[0], ()) if i in self.w.found[x.object]]
        if not there:
            return False
        x.id = next((i for i in there if i not in self.met), there[0])  # two rows alike may be two records
        x.answer = "fill"
        self.met.add(x.id)
        return True

    def _sort(self, x: Item, one: twins.One, r: Row) -> None:
        self._mark(x, r)
        if self._loaded(x):
            self.known.add(x.object, _with(one, id=x.id))
            return
        if not Known._keys(x.object, one):  # it would be added again by every load of this file
            x.why = "nothing to find them by later: give an email address, or a full name and a company or phone number"
            return
        found = self.known.near(x.object, one, x.employer)
        sure = [o for o, why in found if not why]
        if len(sure) == 1:
            x.answer, x.id = "fill", sure[0].id
        near = [(o.id, o.name, o.about, why) for o, why in found]
        if len(sure) > 1:
            twice = f"your CRM has this one {len(sure)} times: clean those up first"
            heard = all(x.noes <= told(self.w.found[x.object].get(o.id, Record({})).values) for o in sure)
            if heard:
                x.answer, x.why, x.id = "same", twice, sure[0].id
                return
            near = [(i, n, a, why or twice) for i, n, a, why in near]
        self._decide(x, near)
        if x.id and x.answer in ("add", "fill", "same"):  # a later row like this one is that record too
            self.known.add(x.object, _with(one, id=x.id))

    def _decide(self, x: Item, near: Sequence[tuple[str, str, str, str]]) -> None:
        """Settle what a row is, given what it may be and any answer a person gave."""
        near = sorted(near, key=lambda n: n[0] not in self.ours)  # ours first: the list shows only so many
        x.seen = [i for i, *_ in near]
        pick = self._pick(x)
        if pick and pick.decision == "new" and self._unseen(pick, x.seen):
            pick = None  # it was given about others
        if pick:
            self.used.add((x.object, x.key, code(x)))
        if x.answer == "skip":  # nothing is clearly the same
            if near and not pick:
                x.answer, x.why, x.near = "check", near[0][3], [n[:3] for n in near]
                self._share_no(x)
                return
            if pick and pick.decision == "same":
                x.id, x.answer = pick.id, "fill"
                if x.id.startswith(NEW):  # said to be the same as a row before it, which may be in the CRM by now
                    first = self._item(x)
                    if first and first.answer in ("check", "skip"):
                        x.answer, x.why = "check", f"the same as {first.key}, which is not settled"
                        x.near = [n[:3] for n in near]
                        self._share_no(x)
                        return
                    x.id = first.id if first else x.id
                if x.id in self.w.found.get("leads", ()):
                    x.answer, x.why = "same", "already in Salesforce as a lead"
                    if x.noes:  # a load changes no lead, so a person has to
                        x.answer, x.why = "skip", "asks to be left alone, and is in Salesforce as a lead: mark it there"
                        return
        if x.answer == "skip":
            mail = x.values.get("email", "") if (self.w.crm, x.object) == ("hubspot", "contacts") else ""
            if mail and (taken := self.known.ones[x.object].get(("email", mail))):
                x.why = f"HubSpot holds each email address once, and {taken[0].name or 'another record'} has this one"
                return
            needs = [n for n in NEEDS[self.w.crm, x.object]
                     if next(c for c in COLUMNS[x.object] if c.name == n).fields[self.w.crm] not in x.values]
            if needs:
                x.why = f"no {' or '.join(needs)}"
                return
            x.answer, x.id = "add", NEW + x.key
            self.adding[x.object, x.id] = x
        elif (x.object, x.id) in self.adding:
            # The same as a row before it: what only this one says is added too, and the first one's own values stay.
            first = self.adding[x.object, x.id]
            crm_field = {c.fields[self.w.crm]: c.name for c in COLUMNS[x.object]}
            other = _other_name(self.w.crm, x, first.values)
            for n, v in x.values.items():
                if n in other and n not in first.values:
                    x.notes.append(f"{crm_field[n]}: {v!r} is not loaded, because {first.key} has another name")
                elif not alike(crm_field.get(n, ""), first.values.setdefault(n, v), v):
                    x.notes.append(f"{crm_field.get(n, n)}: {v!r} is not loaded, because {first.key} says another")
            first.marks += x.marks
            first.noes |= x.noes
            x.answer, x.why, x.company = "same", f"the same as {first.key}", first.company

    def _pick(self, x: Item) -> Pick | None:
        """The answer given about this row, unless the record it names is no longer there: then it is asked again."""
        pick = self.picks.get((x.object, x.key, code(x)))
        if pick is None:
            return None
        shown = frozenset(self._now(x.object, i) for i in pick.shown)
        at = self._now(x.object, pick.id)
        there = at.startswith(NEW) or any(at in self.w.found.get(obj, ()) for obj in (x.object, "leads"))
        return Pick(pick.decision, at, shown) if pick.decision == "new" or there else None

    def _now(self, obj: str, i: str) -> str:
        """The id a record was shown by. A row stands for itself only while it says what it said then."""
        if not i.startswith(NEW):
            return i
        key, _, said = i.removeprefix(NEW).rpartition(" ")
        return NEW + key if any(x.object == obj and x.key == key and x.marks and code(x) == said
                              for x in self.items) else ""

    def _item(self, x: Item) -> Item | None:
        """The item before `x` that a `+` id stands for."""
        return next((i for i in self.items if i is not x and i.object == x.object and NEW + i.key == x.id), None)

    def _unseen(self, pick: Pick, near: Sequence[str]) -> bool:
        """Whether a row may be a record that was not there to see when someone called it new."""
        first = near[:NEAR]
        if set(first) <= pick.shown:
            return False
        rows = {i.removeprefix(NEW) for i in pick.shown if i.startswith(NEW)}
        return not set(first) <= pick.shown | {i.id for i in self.items if i.key in rows}

    def _look_again(self) -> None:
        """The rows of one new person or deal say more together than the first one did alone, and may be a record there
        is. (A company is looked for by its name and website, and the first of its rows is one that has them.)"""
        for x in [x for x in self.adding.values() if x.marks[1:] and x.object != "accounts"]:
            near = [n for n in _alike(self.known, vars(x), x.company)
                    if not n[0].startswith(NEW) and n[0] not in x.seen]  # fmt: skip
            if not near:
                continue
            x.seen += [i for i, *_ in near]
            pick = self._pick(x)
            if pick and pick.decision == "new" and not self._unseen(pick, [i for i, *_ in near]):
                continue
            x.answer, x.near, x.why = "check", near, "its rows together look like this one"
            del self.adding[x.object, x.id]
            for other in self.items:
                if other is not x and (other.object, other.id) == (x.object, x.id):
                    other.answer, other.why = "check", f"the same as {x.key}, which is not settled"

    def _share_no(self, x: Item) -> None:
        """A row that may be someone we add, and says to leave them alone: it counts for them whatever the answer."""
        for i, *_ in x.near:
            if (x.object, i) in self.adding:
                self.adding[x.object, i].noes |= x.noes

    def _leave_alone(self) -> None:
        for x in self.items:
            if not x.noes or x.answer not in ("add", "fill"):
                continue
            there = self.w.found[x.object].get(x.id, Record({})).values
            can = self._marks(x.object)
            left = sorted(x.noes - told(there))
            if x.object == "accounts" and not can:
                x.notes.append("asks to be left alone: your CRM has no field for that on a company, so its people here "
                               "carry it")  # fmt: skip
                continue
            if missing := [NO_IN_WORDS[kind] for kind in left if kind not in can]:
                x.answer, x.why = ("skip" if x.answer == "add" else "check"), (
                    f"asks for no {' and no '.join(missing)}, and your CRM has no field we can mark for that")
                if self.adding.pop((x.object, x.id), None):
                    for other in self.items:  # a later row of the same person goes where the first one does
                        if (other.object, other.id) == (x.object, x.id) and other.answer == "same":
                            other.answer, other.why = "skip", x.why
            else:
                x.values |= dict(can[kind] for kind in left)


# --- what changes --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Diff:
    """One field of a record that is there, where the file says something. `written` is whether the load writes it."""

    item: Item
    column: str
    field: str
    before: str
    after: str
    written: bool
    why: str = ""


def _other_name(crm_name: str, x: Item, there: Mapping[str, str], replaced: Collection[str] = ()) -> set[str]:
    """The name columns of a person's row, when a part of the name is another one there: half of it would make up a
    person. `replaced`: the columns that take the file's value anyway."""
    names = {c.fields[crm_name]: c.name for c in COLUMNS[x.object] if x.object == "contacts" and " name" in c.name}
    other = [n for n, word in names.items() if n not in replaced and there.get(n) and x.values.get(n)
             and not alike(word, there[n], x.values[n])]  # fmt: skip
    return set(names) if other else set()


def differences(w: World, items: Iterable[Item], replace_: Collection[str], details: bool) -> list[Diff]:
    """Each empty field a load fills, each value it replaces because the approver ticked that column
    (`accounts.industry`), and each one that differs and stays."""
    out: list[Diff] = []
    taken: dict[tuple[str, str, str], tuple[Item, str]] = {}  # two rows can fill one record: the first one wins
    for x in items:
        if x.answer != "fill":
            continue
        there = w.found[x.object][x.id].values
        columns = {c.fields[w.crm]: c for c in COLUMNS[x.object]}
        field_of = {c.name: n for n, c in columns.items()}
        ticked = {n for n, c in columns.items() if f"{x.object}.{c.name}" in replace_}
        so_far = {**there, **{n: taken[k][1] for n in columns if (k := (x.object, x.id, n)) in taken}}
        other = _other_name(w.crm, x, so_far, ticked)
        for n, new in x.values.items():
            if n in other and not so_far.get(n):
                out.append(Diff(x, columns[n].name, n, "", new, False, "the rest of the name is another one"))
                continue
            c, was = columns.get(n), there.get(n, "")
            quiet = c is None and bool(kinds_of(n))
            word = c.name if c else "leave me alone" if quiet else "stage"
            by, first = taken.setdefault((x.object, x.id, n), (x, new))
            if was and alike(word, was, new):
                continue
            if by is not x and alike(word, first, new):
                continue  # said already
            why = ""
            if by is not x:
                why = "another row says something else, and came first"
            elif quiet:  # never the other way: `new` is only ever a yes
                pass
            elif was and (c is None or c.detail or n not in ticked or n in other):
                why = "your CRM has a value"
            elif c and c.name == "currency" and there.get(field_of["amount"]):
                why = "your CRM has an amount and doesn't say in which currency"
            elif c and c.detail and not details:
                why = "a contact detail: tick that these may be filled"
            out.append(Diff(x, word, n, was, new, not why, why))
    return out


def dates(files: Sequence[csv_files.File], given: str | None) -> None:
    """Settle how each file with deals writes its dates, or refuse."""
    for f in files:
        if "deals" in f.has:
            f.order = csv_files.date_order(f, given)


def like_it(known: Known, x: Mapping[str, Any], company: str) -> set[str]:
    """The records a planned one may be, looked for again just before it is sent."""
    return {i for i, *_ in _alike(known, x, company)}


def _alike(known: Known, x: Mapping[str, Any], company: str) -> list[tuple[str, str, str]]:
    if x["object"] == "accounts":
        site = next(c for c in COLUMNS["accounts"] if c.name == "website").fields[known.crm]
        found, _ = known.firm(x["name"], _base(x["values"].get(site)) or x["mail"])
        return [(f.id, f.name, f.base) for f in found]
    values = {**x["values"], **x["flags"], **({"Name": x["name"]} if known.crm == "salesforce" else {})}
    one = known.read(x["object"], NEW + x["key"], values, known.place(company))
    return [(o.id, o.name, o.about) for o, _ in known.near(x["object"], one, x["employer"])]
