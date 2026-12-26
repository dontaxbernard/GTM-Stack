"""Contacts, Salesforce leads and deals that look like one, for the monthly cleanup (docs/designs/16-crm-cleanup.md).

The synced copy holds a person's address only as a hash and no name, so the names, addresses and numbers are read from
the CRM when the list is made, and kept only in the cleanup's own folder. Everything here is a question for a person:
two people can share a name, a phone or an address, and a customer can buy the same thing twice.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from gtm_stack import crm_writeback as wb
from gtm_stack.core import days
from gtm_stack.core.client import CallFailed, Client
from gtm_stack.crm import person_ids
from gtm_stack.crm_writeback import cleanup
from gtm_stack.crm_writeback.pace import passing
from gtm_stack.quality import dedupe

# More different names than this on one address, and it is a shared or made-up one ("info@", "none@") that says nothing.
SHARED_BY = 3
# shortcut: of the records alike in one way, only the best 20 are compared with all the others; raise it if a customer
# has more than 20 deals of one name at one company and a duplicate among the rest is missed.
MANY = 20
TWO_YET = "their companies are two until you merge them too"
FAR = timedelta(days=90)  # an open deal and a finished one that close further apart are two orders
MAX_NOES = 40  # "leave me alone" fields read beside the usual ones, such as one for each kind of newsletter


@dataclass(frozen=True)
class One:
    """One person or deal as the list needs it. `rank` sorts the one to keep first."""

    id: str
    name: str  # as the CRM shows it
    company: str = ""  # its id, or a lead's typed company; one for two that are on this month's list as one
    own: str = ""  # its id as it is now
    about: str = ""  # what tells two of them apart, for the person who answers
    emails: frozenset[str] = frozenset()
    phones: frozenset[str] = frozenset()
    state: str = ""  # a deal's: open, won or lost
    terms: tuple[str, str, str] = ("", "", "")  # a deal's amount, currency and close day
    stage: str = ""  # a deal's stage, or how far a person is ("Lead Status")
    rank: tuple[int, ...] = ()


@dataclass(frozen=True)
class Twin:
    keep: One
    merge: One
    safe: bool
    why: str
    doubt: int = 0  # among those that are not safe, the surest first


def plain(name: str) -> str:
    """A name without case, accents, punctuation or spacing."""
    text = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c))
    return " ".join(re.sub(r"[\W_]+", " ", text).split())


def _ranked(ones: Iterable[One]) -> list[One]:
    return sorted(ones, key=lambda x: (x.rank, len(x.id), x.id))


Known = Callable[["Twin"], str | None]


def people(ones: Sequence[One], settled: Known = lambda t: None) -> tuple[list[Twin], list[tuple[Twin, str]]]:
    """Everyone who shares an address, a name and phone number, or a full name at one company, best match first."""
    # shortcut: names match through case, accents and punctuation only, so "Bob" and "Robert" need one address or are
    # missed; add nicknames when a customer's list shows many.
    names: dict[str, set[str]] = defaultdict(set)
    for x in ones:
        for e in x.emails:
            names[e].add(plain(x.name))
    groups: dict[tuple[str, ...], list[One]] = defaultdict(list)
    for x in _ranked(ones):
        name = plain(x.name)
        keys: list[tuple[str, ...]] = [
            ("email", e, name if len(names[e]) > SHARED_BY else "") for e in sorted(x.emails)]  # fmt: skip
        keys += [("phone", name, p) for p in sorted(x.phones) if name]
        keys += [("at", name, x.company)] * (" " in name and bool(x.company))
        for k in keys:
            groups[k].append(x)
    return _best(groups.values(), _person, settled)


def deals(ones: Sequence[One], settled: Known = lambda t: None) -> tuple[list[Twin], list[tuple[Twin, str]]]:
    """Every two deals with one name at one company, best match first. Two finished deals are one only when they agree
    on the money and the day: a customer who buys again is not a duplicate."""
    groups: dict[tuple[str, ...], list[One]] = defaultdict(list)
    for x in _ranked(ones):
        if name := plain(x.name):
            # With no company to go by, everything else has to agree.
            groups[(name, x.company) if x.company else (name, "", *x.terms)].append(x)
    return _best(groups.values(), _deal, settled)


def _best(groups: Iterable[Sequence[One]], judge: Callable[[One, One], Twin | None],
          settled: Known) -> tuple[list[Twin], list[tuple[Twin, str]]]:  # fmt: skip
    """The pairs to ask about, the surest first, and those `settled` gives a reason against. Each record goes into
    one other at most, and none both stays and goes, so any set of answers can be carried out. A
    settled pair holds nobody back: a "no" to a weak match must not hide a clear one."""
    found: dict[frozenset[str], tuple[int, Twin]] = {}
    for some in groups:
        for n, keep in enumerate(some[:MANY]):
            for x in some[n + 1:]:
                if x.id != keep.id and frozenset((keep.id, x.id)) not in found and (t := judge(keep, x)):
                    if keep.company == x.company and keep.own != x.own:
                        t = Twin(keep, x, False, f"{t.why}; {TWO_YET}", t.doubt)
                    found[frozenset((keep.id, x.id))] = len(found), t
    asked: list[Twin] = []
    apart: list[tuple[Twin, str]] = []
    keeps, goes = set[str](), set[str]()
    for _, t in sorted(found.values(), key=lambda f: (not f[1].safe, f[1].doubt, f[0])):
        if why := settled(t):
            apart.append((t, why))
        elif t.merge.id not in keeps | goes and t.keep.id not in goes:
            asked.append(t)
            keeps.add(t.keep.id)
            goes.add(t.merge.id)
    return asked, apart


def _person(keep: One, x: One) -> Twin | None:
    named = plain(keep.name) == plain(x.name)
    apart = bool(keep.company and x.company and keep.company != x.company)
    if keep.emails & x.emails:
        if not named:
            return Twin(keep, x, False, "same email address, but the names differ: may be two people who share it", 4)
        if apart:
            return Twin(keep, x, False, "same name and email address, at two companies", 1)
        if keep.stage and x.stage and plain(keep.stage) != plain(x.stage):
            one, other = sorted((keep.stage, x.stage))  # the same words whichever is kept: `no_longer` compares them
            return Twin(keep, x, False, f"same name and email address, but one's status is {one!r} and the other's "
                                        f"{other!r}")  # fmt: skip
        return Twin(keep, x, True, "same name and same email address")
    if keep.phones & x.phones:
        return Twin(keep, x, False, "same name and phone number; the email addresses differ or one is missing", 2)
    return Twin(keep, x, False, "same name at one company; the email addresses differ or one is missing: may be two "
                                "people", 3)  # fmt: skip


def _deal(keep: One, x: One) -> Twin | None:
    if keep.state == x.state != "open" and keep.terms != x.terms:
        return None
    if keep.state != x.state and ("open" not in (keep.state, x.state) or _far(keep.terms[2], x.terms[2])):
        return None  # last year's order, and this year's
    if (keep.state, keep.terms, plain(keep.stage)) != (x.state, x.terms, plain(x.stage)):
        return Twin(keep, x, False, "same name at one company, but the amount, the date or the stage differs: may be "
                                    "two deals", 2 if keep.state == x.state else 3)  # fmt: skip
    if not (x.terms[0] and x.terms[2]):
        return Twin(keep, x, False, "same name, but no amount or no close date to tell them by: may be two deals", 1)
    if keep.state == "won":
        return Twin(keep, x, False, "same name, amount and close date, and both are won: merging counts the money once")
    if not x.company:
        return Twin(keep, x, False, "same name, amount and close date; neither is linked to a company")
    return Twin(keep, x, True, "same name, company, amount, close date and stage")


def _far(a: str, b: str) -> bool:
    try:
        return abs(date.fromisoformat(a) - date.fromisoformat(b)) > FAR
    except ValueError:  # a day nobody gave, or one written another way
        return False


# --- reading them ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Look:
    """Which fields of a CRM say what the list needs, by kind of record. The first with a value wins."""

    emails: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    title: tuple[str, ...] = ()
    company: tuple[str, ...] = ()  # the company's id
    employer: tuple[str, ...] = ()  # or its name, for a lead that is linked to none
    deals: tuple[str, ...] = ()
    named: tuple[str, ...] = ()
    tied: tuple[str, ...] = ()  # another system finds the record by it, so this is the one to keep
    amount: tuple[str, ...] = ()
    currency: tuple[str, ...] = ()
    closes: tuple[str, ...] = ()
    stage: tuple[str, ...] = ()
    closed: tuple[str, ...] = ()
    won: tuple[str, ...] = ()

    def names(self) -> list[str]:
        return list(dict.fromkeys(n for part in vars(self).values() for n in part))


LOOKS: dict[tuple[str, str], Look] = {
    ("hubspot", "contacts"): Look(
        named=("firstname", "lastname"), emails=("email", "hs_additional_emails"), phones=("phone", "mobilephone"),
        title=("jobtitle",), company=("associatedcompanyid",), employer=("company",), deals=("num_associated_deals",),
        stage=("hs_lead_status",), tied=("salesforcecontactid", "salesforceleadid")),
    ("hubspot", "opportunities"): Look(
        named=("dealname",), amount=("amount",), currency=("deal_currency_code",), closes=("closedate",),
        stage=("dealstage",), closed=("hs_is_closed",), won=("hs_is_closed_won",),
        tied=("salesforceopportunityid", "hs_salesforceopportunityid")),
    ("salesforce", "contacts"): Look(
        named=("Name",), emails=("Email",), phones=("Phone", "MobilePhone"), title=("Title",), company=("AccountId",)),
    ("salesforce", "leads"): Look(
        named=("Name",), emails=("Email",), phones=("Phone", "MobilePhone"), title=("Title",), employer=("Company",),
        stage=("Status",)),
}  # fmt: skip


def read(adapter: wb.Adapter, client: Client, obj: str, rids: Sequence[str], company: Mapping[str, str],
         at: Callable[[str], tuple[str, str]]) -> list[One]:  # fmt: skip
    """The records themselves. `company` is the one each is linked to in the last sync; `at` gives a company's id, the
    same for two that are on this month's list as one, and its name."""
    look = LOOKS[adapter.crm, obj]
    try:
        known = cleanup.MERGERS[adapter.crm].fields(client, obj)
        noes = [n for n in sorted(known) if cleanup.about_consent(n)][:MAX_NOES]
        names = [n for n in dict.fromkeys([*look.names(), *noes]) if n in known]
        found: dict[str, dict[str, Any]] = {}
        for i in range(0, len(rids), adapter.batch):
            found |= adapter.read(client, obj, rids[i:i + adapter.batch], names)
    except CallFailed as err:
        then = ("the CRM is busy or away, so try again later" if passing(err) else
                "give the connection that access, or name the records to merge in merge_records")
        raise wb.WritebackError(f"the {cleanup.PLURAL[obj]} could not be read ({wb.error_code(err)}): {then}") from None
    make = _deal_of if obj == "opportunities" else _person_of
    return [make(rid, {n: str(v) for n, v in r.items() if v not in (None, "")}, look, company.get(rid, ""), at, obj)
            for rid, r in found.items()]  # fmt: skip


def companies(s: cleanup.Snapshot, obj: str) -> list[str]:
    """The ids of the companies a saved person or deal is at."""
    fields = {n for (_, o), look in LOOKS.items() if o == obj for n in look.company}
    return sorted({*s.links.get(cleanup.FAMILY, ()), *(v for n in fields if (v := s.values.get(n)))})


def no_longer(crm: str, p: cleanup.Pair, keep: cleanup.Snapshot, merge: cleanup.Snapshot) -> str | None:
    """Why the list's reason for a pair of people or deals doesn't hold for the records as they are now, or None. Both
    name each company by the id it has now, so two that were not merged after all are still two."""
    look, sides = LOOKS[crm, p.object], (keep, merge)
    make = _deal_of if p.object == "opportunities" else _person_of
    at = [set(companies(s, p.object)) for s in sides]
    linked = [min(at[0] & at[1])] * 2 if at[0] & at[1] else [min(ids, default="") for ids in at]
    main = [_first(s.values, look.company) for s in sides]  # what the list goes by, when a person has more than one
    for company in (linked, main) if look.company else (linked,):
        ones = [make(rid, {n: v for n, v in s.values.items() if n not in look.company}, look, c, lambda i: (i, ""),
                     p.object) for rid, s, c in zip((p.keep, p.merge), sides, company, strict=True)]  # fmt: skip
        found, _ = (deals if p.object == "opportunities" else people)(ones)
        if found and (found[0].safe or p.why in (found[0].why, f"{found[0].why}; {TWO_YET}")):
            return None
    return (f"what the list said of them no longer holds ({p.why}): something changed, or their companies were not "
            "merged. Make the list again")  # fmt: skip


def _first(r: Mapping[str, str], names: Iterable[str]) -> str:
    return next((r[n].strip() for n in names if r.get(n, "").strip()), "")


def _rank(r: Mapping[str, str], look: Look, *more: int) -> tuple[int, ...]:
    """Whoever asked to be left alone comes first, then one another system knows: neither may be merged away. Then the
    one with the most in it."""
    quiet = any(cleanup.asks(n, v) for n, v in r.items())
    return -quiet, -bool(_first(r, look.tied)), *(-n for n in more), -len(r)


def _person_of(rid: str, r: Mapping[str, str], look: Look, company: str,
               at: Callable[[str], tuple[str, str]], obj: str) -> One:  # fmt: skip
    own = _first(r, look.company) or company
    where, named = at(own)
    employer = _first(r, look.employer)
    where = where or (f"named {dedupe.split_name(employer)[0]}" if employer else "")
    emails = [e for n in look.emails for e in re.split(r"[;,\s]+", r.get(n, "").lower()) if "@" in e]
    phones = [r[n] for n in look.phones if n in r]
    told = [*emails, *phones, _first(r, look.title), _first(r, look.stage)]
    told += [f"at {named or employer}"] * bool(named or employer)
    many = _first(r, look.deals)
    return One(rid, cleanup.title(cleanup.Snapshot(r, {}), obj), where,
               about="; ".join(x for x in told if x), emails=frozenset(emails),
               phones=frozenset(k for p in phones for k in person_ids.phone_keys(p)),
               own=own if where else "", stage=_first(r, look.stage),
               rank=_rank(r, look, int(many) if many.isdecimal() else 0))  # fmt: skip


def _deal_of(rid: str, r: Mapping[str, str], look: Look, company: str,
             at: Callable[[str], tuple[str, str]], obj: str) -> One:  # fmt: skip
    where, named = at(company)
    state = ("open" if _first(r, look.closed).lower() != "true" else
             "won" if _first(r, look.won).lower() == "true" else "lost")  # fmt: skip
    amount, currency, day = _first(r, look.amount), _first(r, look.currency), days.shown(_first(r, look.closes))
    told = [f"at {named}" if named else "", f"{amount} {currency}".strip(), state, f"stage {_first(r, look.stage)}",
            f"closes {day}" if day else ""]  # fmt: skip
    return One(rid, cleanup.title(cleanup.Snapshot(r, {}), obj), where,
               about="; ".join(x for x in told if x), state=state,
               terms=(wb.number(amount) or "", currency, day),
               own=company, stage=_first(r, look.stage),
               rank=_rank(r, look, state == "won", state == "lost"))  # fmt: skip
