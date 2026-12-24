"""Two rows of a file that are one person or one deal, for its clean copy (`csv_clean.py`).

A pair is asked about only when one row can hold what both say. When they are at two companies, have two addresses or
phone numbers, or hold two orders, both stay, and `Twins.apart` says why. After a yes the same is checked again, on the
rows as the corrections and the company merges left them. The second row fills the empty cells of the first and is taken
out whole; every id that named it names the first one, and a "do not contact" on either is kept.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from functools import cached_property, partial

from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.crm import csv_files, csv_send, person_ids
from gtm_stack.crm.csv_files import Row, squash
from gtm_stack.crm_writeback import csv_clean, twins

KINDS = {"contacts": "contacts", "opportunities": "deals"}  # and what a file calls them
# What a person's or a deal's second row may say otherwise, when the file gives every row a record id. An email, a
# phone number or a page of their own is not here: two of them need two rows.
DETAIL = re.compile(
    r"(contact|lead|person|deal|opportunity|record|hubspot)*(department|seniority|salutation|owner(name|assigneddate)?|"
    r"created?(date|by|on|at)|date(created|modified)|(last)?(modified|updated)(date|by|on|at)?|"
    r"last(activity|contacted|touch|seen|engagement)(date)?|nextactivity(date)?|lifecyclestage|leadstatus|"
    r"(original|record|lead|deal)source(type|details?|drilldown[12]|data[12])?|"
    r"(lead|hubspot|health|icp)?score|rating|timezone|probability|forecast(category|amount)|"
    r"numberof(associated|times|form|page|sessions)[a-z]*)")  # fmt: skip
STATUS = ("leadstatus", "contactstatus", "status")
NAMED = re.compile(r"(first|last|full|middle|contact|person|lead|prospect)?name")
# A name in two cells, and an address with what was found out about it, belong together.
PERSON = (re.compile(r"(first|last|middle)name|salutation"), csv_clean.TOGETHER[0], csv_clean.TOGETHER[1],
          re.compile(r"mail|verif|valid|bounce|optin|optedin|consent|subscribed"), csv_clean.TOGETHER[3])  # fmt: skip
# What HubSpot lists on a row as `One;Two`: one row can hold both rows' lists. A company is not here: a row has one.
LISTS = re.compile(r"associated(contact|deal|lead|opportunit(y|ie)|ticket|note|call|meeting|task|email)s?(ids?)?")
# Columns that hold a record's id, and whose. `WhoId` is Salesforce's for a person.
ID = re.compile(r"(?:^|[^a-z])ids?(?:[^a-z]|$)|(?-i:[a-z]I[dD]s?(?:[^a-z]|$))", re.IGNORECASE)
WHOSE = {"contacts": re.compile(r"contact|person|people|lead|reportsto|manager|whoid"),
         "opportunities": re.compile(r"deal|opportunit")}  # fmt: skip
COMPANYS = re.compile(r"compan|account|organi[sz]ation")
NOBODYS = re.compile(r"owner|user|createdby|modifiedby|campaign|pipeline|stage")  # not a record of these files
NO = "you said no"
COMPANY = ("name", "company_id", "domain")
BREAK = re.compile(r"([\s;,|/=?&#]+)")  # what stands between two ids in a cell, or around one in a link
LONG = 5  # an id this long can't be a count or an age by accident


class Twins:
    """The people and deals in a cleaner's files."""

    def __init__(self, cleaner: csv_clean.Cleaner, stages: Mapping[str, str]) -> None:
        self.c, self.stages = cleaner, stages
        self.no: set[tuple[str, frozenset[str]]] = set()  # two record ids of a kind a person called different
        self.known: dict[tuple[str, int, str], bool] = {}  # whether a column holds only ids of a kind in these files
        for r in cleaner.rows:
            self._index(r)
        # Which files have each id, as they came: once an id gives way, it is still one of these files' own.
        self.lists = {key: {r.file.name for r in rows} for key, rows in self._with_id.items()}

    @staticmethod
    def kind(r: Row) -> str | None:
        """What a row is. One that holds a person and a deal is a deal: a person can have several."""
        return None if r.listed else "opportunities" if csv_clean.is_deal(r) else (
            "contacts" if "contacts" in r.file.has else None)  # fmt: skip

    def _company(self, r: Row, one: Mapping[str, str]) -> str:
        key = self.c.into.get(r.account, r.account)
        return one.get(key, key)

    def _one(self, r: Row, one: Mapping[str, str]) -> twins.One:
        """A row as the list needs it. `one`: companies on this month's list, by the one each would go into."""
        where = self._company(r, one)
        at = [f"at {name}"] if (name := self.c.label(where)) else []
        own = [f"id {i}"] if (i := r.record_id()) else []
        full = sum(bool(csv_clean.cell(r, n)) for n in range(len(r.cells)))
        quiet = any(csv_clean.is_no(r, n, v) for n, v in enumerate(r.cells))
        if self.kind(r) == "opportunities":
            stage, state = csv_files.outcome(r, self.stages)
            amount, currency, day = (r.get(f) or "" for f in ("amount", "currency", "closed_at"))
            told = [*own, *at, f"{amount} {currency}".strip(), state, *([f"closes {day}"] if day else [])]
            return twins.One(r.here, csv_clean.named(r, csv_clean.DEAL_NAMES), where, self._company(r, {}),
                             "; ".join(filter(None, told)), state=state, stage=stage,
                             terms=(wb.number(csv_files.money(amount)) or amount, currency, day),
                             rank=(-quiet, -(state == "won"), -(state == "lost"), -full))  # fmt: skip
        name, mail = csv_clean.person(r)
        phones = [v for n, v in enumerate(r.cells) if person_ids.PHONE.search(squash(r.file.header[n]))]
        far = csv_clean.named(r, STATUS)
        told = [*own, mail, *phones[:1], r.get("role") or "", far, *at]
        numbers = frozenset(k for p in phones for k in person_ids.phone_keys(p))
        return twins.One(r.here, name or mail, where, self._company(r, {}), "; ".join(filter(None, told)),
                         _mails(r), numbers, stage=far, rank=(-quiet, -full))  # fmt: skip

    def found(self, one: Mapping[str, str], said_no: Callable[[str, twins.Twin], bool],
              ) -> dict[str, tuple[list[twins.Twin], list[tuple[twins.Twin, str]]]]:  # fmt: skip
        """By kind, the pairs worth asking about, and the ones that look alike but can't be one row, with why."""
        out: dict[str, tuple[list[twins.Twin], list[tuple[twins.Twin, str]]]] = {k: ([], []) for k in KINDS}
        rows: dict[tuple[str, str], list[twins.One]] = defaultdict(list)
        for r in self.c.rows:
            if (kind := self.kind(r)) and (x := self._one(r, one)).name:
                rows[kind, r.file.name].append(x)

        # shortcut: only rows of one file are compared, so a person in two files stays twice; revisit when a business
        # keeps its people in several files and asks for one.
        def settled(kind: str, t: twins.Twin) -> str | None:
            why = self.apart(kind, self.c.at[t.keep.id], self.c.at[t.merge.id], one)
            return why or (NO if said_no(kind, t) else None)

        for (kind, _), some in rows.items():
            asked, apart = (twins.deals if kind == "opportunities" else twins.people)(some, partial(settled, kind))
            told = {t.merge.id for t in asked}
            out[kind][0].extend([*asked, *(t for t, why in apart if why == NO)])
            for t, why in apart:  # once for each row
                if why != NO and t.merge.id not in told:
                    told.add(t.merge.id)
                    out[kind][1].append((t, why))
        return out

    def apart(self, kind: str, stay: Row, r: Row, one: Mapping[str, str]) -> str | None:
        """Why one row can't hold what these two say, or None."""
        at, here = self._company(r, one), self._company(stay, one)
        said = any(csv_clean.cell(r, i) for f in COMPANY for i in r.file.columns.get(f, ()))
        if here and at != here and (at or said):
            return "they are at different companies"
        if kind == "opportunities":
            (_, was), (_, now) = (csv_files.outcome(x, self.stages) for x in (r, stay))
            if was not in ("open", now):
                return f"the one that would be left out is {was}, and the other is not: keep that one instead"
        for i in self.c.unlike(stay, r, lambda i, key: self._minor(kind, stay, r, i, key, one),
                               _together(kind)):  # fmt: skip
            return f"each says something of its own under {r.file.header[i] or f'column {i + 1}'!r}"
        gone, new = r.record_id(), stay.record_id()
        if (gone and any(x is stay for x, *_ in self._pointing(kind, gone, r))) or (
                new and any(x is r for x, *_ in self._pointing(kind, new, r))):  # fmt: skip
            return "one names the other by its record id"
        return self._unsure(kind, stay, r, gone, new) if gone and new and gone != new else None

    def _minor(self, kind: str, stay: Row, r: Row, i: int, key: str, one: Mapping[str, str]) -> bool:  # fmt: skip
        """Whether two rows about one person or deal may differ in this cell."""
        f, cell, has = r.file, csv_clean.cell(r, i), csv_clean.cell(stay, i)
        together = bool(r.account) and self._company(r, one) == self._company(stay, one)
        records = f.kind == KINDS[kind]  # its id column is about these
        if LISTS.fullmatch(key):
            return True
        if i in f.own_id:
            return records
        if i in f.columns.get("company_id", ()):  # as written: a name can place a row whose id says otherwise
            return {one.get(x, x) for x in _held(cell)} == {one.get(x, x) for x in _held(has)}
        if any(i in f.columns.get(name, ()) for name in ("name", "industry", "region", "employees")):
            return together and ";" not in cell  # one company, spelled or numbered two ways
        if i in f.columns.get("domain", ()):
            site = crm.own_site(cell)
            return together and bool(site) and site == crm.own_site(has)
        if kind == "contacts":
            if "@" in cell:  # nothing but addresses the other row has
                return not re.search(r"\w", csv_send.IN_TEXT.sub("", cell)) and _in(cell) <= _mails(stay)
            if person_ids.PHONE.search(key):
                keys = person_ids.phone_keys(cell)
                return bool(keys) and not person_ids.EXTENSION.search(cell.lower()) and (
                    keys <= person_ids.phone_keys(has))  # fmt: skip
            known = bool(NAMED.fullmatch(key)) or i in f.columns.get("role", ())
        else:
            known = bool(has) and any(i in f.columns.get(x, ()) for x in ("stage", "amount", "currency", "closed_at"))
        return bool(known or csv_clean.ADDRESS.fullmatch(key)
                    or (records and f.name in self.c.one_each and DETAIL.fullmatch(key)))  # fmt: skip

    # --- the ids that name a row ---

    @cached_property
    def _with_id(self) -> dict[tuple[str, str], list[Row]]:
        """The people and deals by kind and record id."""
        out = defaultdict(list)
        for r in self.c.rows:
            if (kind := self.kind(r)) and r.file.kind == KINDS[kind] and (i := r.record_id()):
                out[kind, i].append(r)
        return out

    @cached_property
    def _named_by(self) -> dict[str, dict[tuple[str, int], Row]]:
        """Each cell that holds a person's or a deal's record id, by the id."""
        return {i: {} for _, i in self._with_id}

    def _index(self, r: Row) -> None:
        for n, cell in enumerate(r.cells):
            for i in _held(cell):
                if i in self._named_by:
                    self._named_by[i][r.here, n] = r

    def _pointing(self, kind: str, gone: str, r: Row) -> list[tuple[Row, int, bool]]:
        """Each cell that may name the person or deal of row `r` by its id, and whether that is sure. A file's own ids
        name its rows, so they count in another file only: a list of who unsubscribed, or an order's lines."""
        out = []
        for (_, n), x in self._named_by.get(gone, {}).items():
            own = n in x.file.own_id
            if gone not in _held(x.cells[n]) or (own and x.file is r.file):
                continue
            key, numbered = squash(x.file.header[n]), own or bool(ID.search(x.file.header[n]))
            ours = bool(WHOSE[kind].search(key)) or (own and x.file.kind == KINDS[kind])
            other = NOBODYS.search(key) or (not ours and (
                own or any(p.search(key) for p in (COMPANYS, *WHOSE.values()))))  # fmt: skip
            if not other and (numbered or len(gone) >= LONG):
                out.append((x, n, numbered and ours and self._all_known(kind, x, n)
                            and (not own or _same(kind, r, x))))  # fmt: skip
        return out

    def _unsure(self, kind: str, stay: Row, r: Row, gone: str, new: str) -> str | None:
        """Why the id of a row that goes can't be followed everywhere, or None."""
        if (kind, frozenset((gone, new))) in self.no:
            return "you said no to the same two record ids in another file"
        for f in self.c.files:
            for number, cells in zip(f.skipped, f.left, strict=True):
                if any(gone in _held(cell) for cell in cells):
                    return f"row {number} of {f.name} may name it by its record id, and can't be read: fix that row"
        if any(self.c.out.get((x.file.name, x.number), (x, stay))[1] is not stay
                          for x in self._with_id.get((kind, gone), [])):  # fmt: skip
            return "its record id is on another row too, which went into somebody else"
        for x, n, sure in self._pointing(kind, gone, r):
            if not sure:
                return (f"row {x.number} of {x.file.name} may name it by its record id, under {x.file.header[n]!r}, "
                        "and nobody can tell for sure")  # fmt: skip
            if n in x.file.own_id and any(y.file is x.file and self._two(kind, y, x)
                                          for y in self._with_id.get((kind, new), [])):  # fmt: skip
                return f"{x.file.name} has rows about both, and one row there can't hold what they say"
        return None

    def _two(self, kind: str, y: Row, x: Row) -> bool:
        """Whether two rows of another file, about the two ids that would be one, say they are two. Rows that only
        point to a person, such as calls or visits, say nothing of that. A deal's do: its lines would count twice."""
        if (y.file.name, y.number) in self.c.out or (kind == "contacts" and not any(csv_clean.person(x))):
            return False
        return any(True for _ in self.c.unlike(y, x, lambda i, key: self._minor(kind, y, x, i, key, {}),
                                               _together(kind)))  # fmt: skip

    def _all_known(self, kind: str, x: Row, n: int) -> bool:
        """Whether every id in this column of the file is one of these files' own: another tool's would not be. A
        file's own ids say so only when another file has them too."""
        key, own = (x.file.name, n, kind), n in x.file.own_id
        if key not in self.known:
            self.known[key] = all(
                self.lists.get((kind, i), set()) - ({x.file.name} if own else set())
                for r in self.c.rows if r.file is x.file for i in _held("".join(_as_it_was(r).cells[n : n + 1])))
        return self.known[key]

    # --- after a yes ---

    def differ(self, kind: str, one: str, other: str) -> None:
        """Keep two rows a person called different apart in every file, by their record ids."""
        ids = {str(self.c.at[i].record_id() or "") for i in (one, other) if i in self.c.at} - {""}
        self.no |= {(kind, frozenset(ids))} if len(ids) > 1 else set()

    def about(self, here: str) -> str:
        """What tells a row from another, as it is now."""
        return self._one(self.c.at[here], {}).about if here in self.c.at else ""

    def join(self, kind: str, keep: str, gone: str, names: tuple[str, str]) -> str | None:
        """Make one row of two. Returns why not, when it can't be done."""
        stay, r = self.c.at.get(keep), self.c.at.get(gone)
        if stay is None or r is None or stay.file is not r.file or {self.kind(stay), self.kind(r)} != {kind}:
            return "a row is not in the files"
        if any(self._one(_as_it_was(x), {}).name != name for x, name in zip((stay, r), names, strict=True)):
            return "the files don't say what the list said"
        if why := self.apart(kind, stay, r, {}):
            return why
        old, new = r.record_id(), stay.record_id()
        what = "person" if kind == "contacts" else "deal"
        self.c.fill(stay, r, what, _together(kind))
        why = f"from row {r.number} of {r.file.name}, the same {what}"
        for i in range(len(r.cells)):
            key, value, has = squash(r.file.header[i]), csv_clean.cell(r, i), "".join(stay.cells[i : i + 1])
            if not value:
                continue
            if csv_clean.refuses(key, value, has):
                self.c.put(stay, i, value, why)
            elif LISTS.fullmatch(key):
                more = [x.strip() for x in value.split(";") if x.strip() not in map(str.strip, has.split(";"))]
                self.c.put(stay, i, ";".join([has, *more]), why)
        self._index(stay)  # it may hold ids now that only the other row held
        self.c.out[r.file.name, r.number] = r, stay
        if any(x.file is r.file and (x.file.name, x.number) not in self.c.out
               for x in self._with_id.get((kind, str(old)), [])):  # fmt: skip
            old = None  # another row of the file still has this id
        if not (old and new) or old == new:
            return None
        for x, n, _ in self._pointing(kind, old, r):
            if (x.file.name, x.number) not in self.c.out:
                self.c.put(x, n, _renamed(x.cells[n], old, new, csv_clean.raw_id(stay, new)), f"merged into {names[0]}")
                self._index(x)  # the one it names now may go into another later in this plan
                if x in self._with_id.get((kind, old), []) and x.record_id() == new:  # it is about that one from now on
                    self._with_id[kind, old].remove(x)
                    self._with_id[kind, new].append(x)
        return None


def _together(kind: str) -> tuple[re.Pattern[str], ...]:
    return PERSON if kind == "contacts" else csv_clean.TOGETHER


def _mails(r: Row) -> frozenset[str]:
    return frozenset(x for cell in csv_files.email_cells(r) for x in _in(cell))


def mails_in(cells: Sequence[str]) -> set[str]:
    return {x for cell in cells for x in _in(cell)}


def _in(cell: str) -> frozenset[str]:
    return frozenset(x.lower() for x in csv_send.IN_TEXT.findall(cell))


def _held(cell: str) -> set[str]:
    """The record ids a cell may hold, as `csv_files.clean_id` writes them."""
    return {i for x in BREAK.split(cell)[::2] if (i := _an_id(x))}


def _an_id(x: str) -> str:
    return "" if not x or "@" in x or csv_files.ROUNDED_ID.fullmatch(x) else str(csv_files.clean_id(x, ""))


def _renamed(cell: str, old: str, new: str, written: str) -> str:
    """The cell with one id for another, once, and everything else as it was."""
    parts, out, there = BREAK.split(cell), "", False
    for between, x in zip(["", *parts[1::2]], parts[::2], strict=True):
        if (i := _an_id(x)) in (old, new):
            if there:
                continue
            there, x = True, written if i == old else x
        out += between + x
    return out


def _same(kind: str, r: Row, x: Row) -> bool:
    """Whether a row of another file with this record id can be about the same one: it has the name or an address of
    row `r`, or neither to tell by."""
    if kind == "opportunities":
        a, b = (csv_clean.named(y, csv_clean.DEAL_NAMES) for y in (r, x))
        return not b or twins.plain(a) == twins.plain(b)
    a, b = (csv_clean.person(y)[0] for y in (r, x))
    return bool(_mails(r) & _mails(x)) or (twins.plain(a) == twins.plain(b) if b else not _mails(x))


def _as_it_was(r: Row) -> Row:
    return Row(r.file, r.number, r.file.table[r.number - 1], r.account)
