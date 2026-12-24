"""Clean copies of a business's CSV files, from the answers a person gave. The files themselves are only read.

A clean copy is the file as it was, cell for cell and row for row, but for these changes, each kept as a `Change`:

- **A correction** writes the approved value over the one the person saw, or into the cells that were empty.
- **Two companies that are one**: the rows about the one merged away take the kept company's name and website. A
  second row about it in the same file is taken out, whole, into a file of its own, and fills the empty cells of the one
  that stays. It is taken out only when nothing it says would be lost sight of (`_both`): a row with another person, or
  another order, stays where it is. A row never leaves a file because of a row in another file, and a person's or a
  deal's row never leaves at all.

What doesn't fill an empty cell: a part of an address, a person or a status that the two rows don't agree on, an amount
in what may be another currency, or a signal beside another signal's source, since the parts belong together. A "do not
call" or an opt-out on either row is kept.

A copy is written the way its file was read. One that is not UTF-8 is read as Windows text, a guess, and writing it back
the same way gives every cell nobody changed its own bytes again.

`kept_whole` checks a finished copy against the original with none of this file's own reasoning: every cell is there,
or is on the list of changes, or is in a row that was taken out.
"""

from __future__ import annotations

import csv
import io
import re
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from gtm_stack import crm
from gtm_stack import crm_writeback as wb
from gtm_stack.crm import csv_files, csv_send
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm.csv_files import EMPTY, File, Row, squash
from gtm_stack.quality import dedupe

OWN = "csv:"  # what the warehouse puts before a record's id
# What a person may correct, by the name the lists show, with where it is read from (`mapping.DEFAULTS["csv"]`).
FIELDS = {
    "accounts": {"name": "name", "website": "domain", "industry": "industry", "country": "region",
                 "employees": "employees", "owner": "owner"},
    "contacts": {"job title": "role", "email": "email"},
    "opportunities": {"stage": "stage", "amount": "amount"},
}  # fmt: skip
SPELLED = {"name", "website", "industry", "country", "owner", "job title", "stage"}  # the ones a spelling can be off in
# On a person's row a plain `Country` or `Owner` may be the person's: an empty one is filled only under these headers.
COMPANYS = re.compile(r"company|account|billing|hq|organi[sz]ation")
# Columns whose cells mean something only together. One is filled only when the rows agree on the rest of its group.
TOGETHER = (re.compile(r"address|street|city|state|province|region|county|zip|postal|postcode|country"),
            re.compile(r"currency|revenue|amount|value|arr|mrr|budget|price|spend"),
            re.compile(r"contact|person|buyer|firstname|lastname|fullname|phone|mobile|cell|tel|directline|extension|email|title|role"),
            re.compile(r"status|stage|cancel|churn|closed|renew|expir|contract|plan|subscription|lost"))  # fmt: skip
# A CRM's own sums and dates about them: `Number of Associated Contacts`, `Last Contacted`.
SUMS = re.compile(
    r"^(numberof|num|total|recent|last(?!name)|first(?!name)|next|days)|count(?!ry)|donot|dont|opt(out|in)")
# What is the company's own, so a second row may say otherwise and still be the same company. A whole header, since
# `Job Address` and `CEO LinkedIn` are not. A header that is not here keeps both rows: a list can be of anything.
ADDRESS = re.compile(r"(company|account|billing|hq|headquarters|office|main|primary|mailing)*((street|address|city|"
                     r"town|state|province|region|county|zip|postal|postcode|code|country|line)[0-9]*)+")  # fmt: skip
DETAIL = re.compile(
    r"(company|account|hubspot|main|primary)*(phone(number)?|fax(number)?|(sub)?(industry|sector|vertical)(group)?|"
    r"(naics|sic)(code)?|currency|(numberof)?employees(range)?|headcount|size|annualrevenue(range)?|revenue(range)?|founded|"
    r"year(founded|started)|foundedyear|owner(name|assigneddate)?|created?(date|by|on|at)|date(created|modified)|"
    r"(last)?(modified|updated)(date|by|on|at)?|last(activity|contacted|touch|seen|engagement)(date)?|nextactivity(date)?|"
    r"lifecyclestage|leadstatus|(accounts|leads|originals|records)ource(type|details?|drilldown[12]|data[12])?|"
    r"(lead|hubspot|health|icp)?score|rating|tier|segment|timezone|websiteurl|url|domains?|additionaldomains|logo(url)?|"
    r"(linkedin|facebook|twitter|x|instagram|youtube|social)(company)?(page|url|profile|handle|link|bio|followers)*|"
    r"tickersymbol|ispublic|ownership|webtechnologies|totalmoneyraised|numberof(associated|open|child|times|form|page|"
    r"sessions|contacts|deals)[a-z]*)")  # fmt: skip
# Other ways a cell says to leave them alone, beside `csv_send.SAYS_SO`: with letters and spaces only.
LEAVE = re.compile(r"\b(do no?t|don ?t|never|stop( all)?|no( more| further)) ?(please )?(ever )?(e ?mail|call|"
                   r"contact|phone|ring|text|solicit|sms|disturb|market)(?!ed)|\bno (calls|calling|contacting|texts)|"
                   r"\bdn[ce]\b|\bopt(ed|ing)? ?out|\bunsubscribe|\bremove (from|me|us|them)\b|\btake (me|us|them) off|"
                   r"\b(ask(ed|s)?|want(ed|s)?|wish(ed|es)?|request(ed|s)?|told)( (me|us))?( (to|not|be))* "
                   r"(stop|removed?|removal|left alone|no contact|erased?|erasure|deleted?|deletion|forgotten)|"
                   r"\bno longer wants?\b|\bleave (me|us|them|him|her) alone|\bgdpr\b|\bdo not pursue|\bdeceased\b")
# Headers where a yes says so: the import's own, and the ones about calls.
NO_HEADER = re.compile(rf"{csv_send.OPT_OUT.pattern}|donotc|dontc|donotphone")
PARENT = re.compile(r"parent")
SHARED = ("its record id is on rows with different company names, or with and without one, so nobody can tell which is "
          "meant: fix the ids first")  # fmt: skip
NOT_UTF8 = ("is not saved as UTF-8, so letters like é can't be moved safely: open it, save it as CSV UTF-8 and bring "
            "the files in again")  # fmt: skip
DEAL_NAMES = ("dealname", "opportunityname", "deal", "opportunity")


@dataclass
class Change:
    """One cell that differs between a file and its clean copy, or, with `kept` False, one that was in a row taken out
    and says something else than the row that stays."""

    file: str
    row: int
    column: int
    header: str
    before: str
    after: str
    why: str
    kept: bool = True


class Cleaner:
    """The files, open for changes in memory. Apply the corrections first, then the merges, as in a CRM."""

    def __init__(self, files: Sequence[File]) -> None:
        self.files = files
        self.book, self.rows, _ = csv_files.link(files, Counter())
        self.was = {r.here: r.account for r in self.rows}
        self.by: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            r.cells = list(r.cells)  # `File.table` keeps the originals
            if r.account:
                self.by[r.account].append(r)
        self.values = {key: dict(c.values) for key, c in self.book.companies.items()}
        self.changes: dict[tuple[str, int, int], Change] = {}
        self.out: dict[tuple[str, int], tuple[Row, Row]] = {}  # a row taken out, and the one that stays
        self.at = {r.here: r for r in self.rows}
        # Files whose company ids are these files' own, and not another tool's: one of them put somebody in a company.
        self.ours = {r.file.name for r in self.rows if not r.listed and r.account and any(
            r.account in _ids(r.cells, i, r.file.name) for i in r.file.columns.get("company_id", ()))}  # fmt: skip
        ids = {f.name: [r.record_id() for r in self.rows if r.file is f] for f in files}
        self.one_each = {name for name, some in ids.items() if all(some) and len(set(some)) == len(some)}
        self.shared = {key for key, rows in self.by.items() if _names_differ(rows)}
        self.beside: dict[str, tuple[Row, Row]] = {}  # a second row about one company that stays, and the first
        # Rows by each record id they point to a company with, and those that name companies in a list or as a parent.
        self.holding: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            self._hold(r, self._pointers(r))
        self.naming = [r for r in self.rows if any(_parents(r)) or (not r.listed and any(
            ";" in "".join(r.cells[i : i + 1]) for i in r.file.columns.get("name", ())))]  # fmt: skip
        self.unsaid: list[str] = []  # companies where only one of the rows that stay can say "do not contact"

    # --- what could be corrected ---

    def label(self, key: str) -> str:
        """A company as a person knows it."""
        v = self.values.get(key, {})
        return str(v.get("name") or v.get("domain") or "")

    def records(self, obj: str) -> dict[str, tuple[str, list[Row]]]:
        """Every record a correction could be about: its id, what a person knows it by, and its rows. One nobody could
        tell from another (a person with no name and no address) is left out."""
        if obj == "accounts":
            return {key: (self.label(key), self.by[key]) for key in self.values if self.label(key)}
        out = {}
        for r in self.rows:
            if obj == "contacts" and "contacts" in r.file.has:
                who = _person(r)
            elif obj == "opportunities" and _is_deal(r):
                who = _named(r, DEAL_NAMES)
            else:
                continue
            if who:
                out[r.here] = f"{who}, {at}" if (at := self.label(r.account)) else who, [r]
        return out

    def current(self, obj: str, rows: Sequence[Row], name: str) -> str | None:
        """The value a record has now, as written in its cell; "" when it has none and one could be typed, None when
        the files have no place for one."""
        for r in rows:
            for i in self._places(obj, r, name):
                if i < len(r.cells) and not _empty(r.cells[i]):
                    raw = r.cells[i]
                    return " ".join((r.company() or "").split()) if name == "name" and _several(r, raw) else raw
        return "" if any(self._places(obj, r, name) for r in rows) else None

    def _places(self, obj: str, r: Row, name: str) -> list[int]:
        """The columns of this row that hold such a value of this record."""
        return [i for i in r.file.columns.get(FIELDS[obj][name], ())
                if obj != "accounts" or r.listed or name not in ("country", "owner")
                or COMPANYS.search(squash(r.file.header[i]))]  # fmt: skip

    def correct(self, obj: str, rid: str, name: str, was: str, value: str) -> str | None:
        """Write one approved value. Returns why not, when it can't be."""
        rows = self.by.get(rid, []) if obj == "accounts" else [r for r in [self.at.get(rid)] if r is not None]
        if (why := unfit(name, value)) is not None:
            return why
        if not rows or self.current(obj, rows, name) != was:
            return "the file doesn't say what the list said"
        if obj == "accounts" and rid in self.shared:
            return SHARED
        if not value.isascii() and (f := next((r.file for r in rows if r.file.guessed_text), None)):
            return f"{f.name} {NOT_UTF8}"
        if _says_no(was):
            return "it says not to contact them, and a correction would take that away"
        source, why = FIELDS[obj][name], "corrected" if was else "filled in"
        for r in rows:
            places = self._places(obj, r, name)
            if not was:
                for i in places[:1]:
                    self._set(r, i, value, why)
                continue
            for i in places:
                if i >= len(r.cells):
                    continue
                first, *rest = r.cells[i].split(";") if name == "name" and _several(r, r.cells[i]) else [r.cells[i]]
                if first == was or (rest and " ".join(first.split()) == was):
                    self._set(r, i, ";".join([value, *rest]), why)
        if obj == "accounts":
            self.values[rid][source] = value
        return None

    # --- two companies that are one ---

    def cannot(self, keep: str, gone: str, others: Sequence[str], names: tuple[str, str]) -> str | None:
        """Why these two must stay two, whatever the person said, or None. `others` merge into the same one."""
        if keep not in self.values or gone not in self.values:
            return "a company is not in the files"
        if any(" ".join(str(self.book.companies[k].values.get("name") or "").split()) != " ".join(n.split())
               for k, n in zip((keep, gone), names, strict=True)):  # fmt: skip
            return "the files don't say what the list said"
        group = [keep, *others, gone]
        if self.shared & set(group):
            return SHARED
        if ";" in str(next((v for k in group if (v := self.values[k].get("name"))), "")):
            return ("the name that would stay has a semicolon in it, and would read as two companies: change it in "
                    "your file and bring the files in again")  # fmt: skip
        for key in group:
            for r in self.by[key]:
                for i in _parents(r):
                    if any(k != key and self._means(r, i, k) for k in group):
                        return "one is the other's parent company"
        for f in self.files:
            for number, cells in zip(f.skipped, f.left, strict=True):
                said = {" ".join(x.split()) for c in cells for x in (c, *c.split(";"))} - {""}
                ids = [*f.columns.get("company_id", ()), *(f.own_id if f.kind == "companies" else ()),
                       *(i for i, h in enumerate(f.header) if PARENT.search(squash(h)))]  # fmt: skip
                if " ".join(names[1].split()) in said or any(gone in _ids(cells, i, f.name) for i in ids):
                    return (f"row {number} of {f.name} may name it, and can't be read because it doesn't fit the "
                            "file's columns: fix that row and bring the files in again")  # fmt: skip
        guessed = next((f.name for f in self.files if f.guessed_text), None)
        if guessed and len(self.files) > 1 and not all(
                f"{k}{self.values[k].get('name') or ''}{self.values[k].get('domain') or ''}".isascii() for k in group):
            return f"{guessed} {NOT_UTF8}"
        return None

    def nothing_to_do(self, keep: str, gone: str) -> bool:
        """Whether these two already read as one: a yes would change nothing, so it is not worth asking again. So it
        is with two files that each list the company, or two rows about two people or orders at it."""
        a, b = (self.values.get(k, {}) for k in (keep, gone))
        if not a.get("domain") or any(a.get(f) != b.get(f) for f in ("name", "domain")):
            return False
        ours = [r for k in (keep, gone) for r in self.by[k] if r.listed]
        return {r.account for r in ours} == {keep, gone} and all(
            self._both(stay, r, (keep, gone)) for stay, r in self._sides(ours))  # fmt: skip

    def in_one_file(self, group: Sequence[str]) -> dict[tuple[str, str], list[str]]:
        """Of companies that already read as one, each two with a row in the same file, and the columns both rows must
        stay for. With none, one of the two can go, whichever file has the row they were both matched to."""
        found: dict[tuple[str, str], list[str]] = {}
        first: dict[str, str] = {}
        same: dict[tuple[str, tuple[str, ...]], str] = {}  # what a row says, and the company that has said it
        for r in (r for key in group for r in self.by[key] if r.listed):
            says = r.file.name, tuple(r.cells)
            stay = same.get(says) or first.setdefault(r.file.name, r.account)
            if (pair := (stay, r.account)) not in found and stay != r.account:
                ours = [x for key in pair for x in self.by[key] if x.listed]
                found[pair] = [] if not self.nothing_to_do(*pair) else list(dict.fromkeys(
                    header for a, b in self._sides(ours) for header in self._both(a, b, pair)))  # fmt: skip
            same.setdefault(says, r.account if found.get(pair) else stay)
        return found

    @staticmethod
    def _sides(listed: Sequence[Row]) -> Iterator[tuple[Row, Row]]:
        """In each file, the first of these rows, with every other one that is about another record."""
        first: dict[str, Row] = {}
        for r in listed:
            stay = first.setdefault(r.file.name, r)
            if r.account != stay.account:
                yield stay, r

    def _both(self, stay: Row, r: Row, group: Sequence[str]) -> list[str]:
        """The columns both rows must stay for, because they say two things that no company has only one of: anything
        but the company's own details. In a file with a record id on every row those are what a CRM keeps of a company
        (`DETAIL`); in any other list, its name, website, address, industry, size and owner."""
        if r.record_id() == r.account and stay.record_id() not in (None, *group):
            return ["its record id"]  # other rows may point to it, and the one that stays has no other to give them
        apart = []
        records = stay.file.name in self.one_each  # one row for each record
        own = {i for f in ("name", "domain", *(FIELDS["accounts"].values())) for i in r.file.columns.get(f, ())}
        own |= {*r.file.own_id, *_parents(r)}
        for i, key in enumerate(map(squash, r.file.header)):
            a, b = _cell(stay, i), _cell(r, i)
            if not b or _tidy(a) == _tidy(b) or any(_refuses(key, x, "") for x in (a, b) if x):
                continue  # one no is as good as two, and is the one kept
            if not a and (_says_no(b) or self._agree(stay, r, i)):
                continue  # it takes this one's
            if _says_no(a) or _says_no(b) or (i not in own and not (ADDRESS.fullmatch(key) or (records and (
                    DETAIL.fullmatch(key) or i in _signals(r))))):  # fmt: skip
                apart.append(r.file.header[i] or f"column {i + 1}")
        return apart

    def _means(self, r: Row, i: int, key: str) -> bool:
        """Whether a cell names this company, by its record id or its exact name."""
        said = " ".join(r.cells[i].split())
        return bool(said) and (csv_files.clean_id(said, r.file.name) == key or said == " ".join(
            str(self.book.companies[key].values.get("name") or "").split()))  # fmt: skip

    def merge(self, keep: str, gone: Sequence[str]) -> None:
        """Make one company of these."""
        group = [keep, *gone]
        old_names = {" ".join(str(self.values[k].get("name") or "").split()) for k in gone}
        name, site = (next((v for k in group if (v := self.values[k].get(f))), None) for f in ("name", "domain"))
        why = f"merged into {self.label(keep) or keep}"
        listed = [r for key in group for r in self.by[key] if r.listed]
        no = [(r, i, v) for r in listed for i, v in enumerate(r.cells) if _no(r, i, v)]
        ids: dict[str, str] = {}  # a record id that is no more, and the one that takes its place, as its file writes it
        for stay, r in self._sides(listed):
            if not self._both(stay, r, group):
                self._fill(stay, r)
                self.out[r.file.name, r.number] = r, stay
            else:
                self.beside[r.here] = r, stay
            if (old := r.record_id()) == r.account and (new := stay.record_id()) in group and old != new:
                ids.setdefault(old, _raw_id(stay, new))
        if not listed:  # the id is the one the kept company's own rows carry, or the first there is
            has = [k for k in group if any(csv_files.company_id(r) == k for r in self.by[k])]
            ids = dict.fromkeys(has[1:], next(
                (v for r in self.by[has[0]] if csv_files.company_id(r) == has[0]
                 and (v := (r.get("company_id") or "").split(";")[0].strip())), "")) if has else {}  # fmt: skip
        for old, new in ids.items():  # in another file that one gave way too: each id goes to where it ends, always
            seen = {old}
            while (into := csv_files.clean_id(new, "")) in ids and into not in seen:  # two files can disagree
                seen.add(into)
                new = ids[into]
            ids[old] = new
        stays = [r for r in listed if (r.file.name, r.number) not in self.out]
        for key in group:
            for r in self.by[key]:
                if (r.file.name, r.number) in self.out:
                    continue
                for field, value in (("name", name), ("domain", site)):
                    # The kept company's own rows only gain what it had nowhere.
                    if value and (key != keep or not self.values[keep].get(field)):
                        was = {str(v.get(field) or "") for v in (self.book.companies[key].values, self.values[key])}
                        self._rename(r, field, str(value), why, was - {""}, only_empty=key == keep)
        self._point(ids, stays, why)
        self._names(old_names - {str(name)}, str(name or ""), group, why)
        self._no_to_all(no, stays, str(name or site or keep))
        self.values[keep] |= {f: v for f, v in (("name", name), ("domain", site)) if v}
        for key in gone:
            self.by[keep] += self.by.pop(key)
            del self.values[key]

    def _no_to_all(self, no: Sequence[tuple[Row, int, str]], stays: Sequence[Row], name: str) -> None:
        """Someone who said no on one row said it for the company: every row that stays says so too, where it can."""
        for r in stays if no else ():
            for source, i, value in no:
                key = squash(source.file.header[i])
                for here, h in enumerate(r.file.header):
                    if squash(h) == key and _refuses(key, value, "".join(r.cells[here : here + 1])) and (
                            value.isascii() or r.file is source.file):  # fmt: skip
                        self._set(r, here, value, f"from row {source.number} of {source.file.name}, the same company")
            if not any(_no(r, i, v) for i, v in enumerate(r.cells)):
                self.unsaid.append(f"{name} (row {r.number} of {r.file.name})")

    def _rename(self, r: Row, field: str, value: str, why: str, was: set[str], *, only_empty: bool) -> None:
        """Give a row the kept company's name or website, in every column that held the old one. On a person's or a
        deal's row that is the merged company's (`was`): their own website, or another employer's name, stays."""
        columns = r.file.columns.get(field, ())
        filled = [i for i in columns if i < len(r.cells) and not _empty(r.cells[i])]
        if not filled:
            for i in columns[:1]:
                self._set(r, i, value, why)
        elif not only_empty:
            for i in filled:
                first, *rest = r.cells[i].split(";") if field == "name" and _several(r, r.cells[i]) else [r.cells[i]]
                if first.strip() == r.get(field) if r.listed else any(
                        dedupe.same_name(first, w) or " ".join(first.split()) == " ".join(w.split()) if field == "name"
                        else dedupe.base_domain(first) == dedupe.base_domain(w) for w in was):  # fmt: skip
                    self._set(r, i, ";".join([value, *rest]), why)

    def _point(self, ids: Mapping[str, str], stays: Sequence[Row], why: str) -> None:
        """Rows that name a company by a record id that is no more now name the one that took its place."""
        ours = {r.here for r in stays}
        for r in {r.here: r for k in ids for r in self.holding[k]}.values():
            if (r.file.name, r.number) in self.out:
                continue
            for i in self._pointers(r):
                if i in r.file.own_id and r.listed and (r.here not in ours or r.here in self.beside):
                    continue  # another company's row, or one that stays as a record of its own
                held = "".join(r.cells[i : i + 1]).split(";")
                now = [ids.get(k or "", x) for k, x in zip(_ids(r.cells, i, r.file.name), held, strict=True)]
                if now != held:
                    self._set(r, i, ";".join(dict.fromkeys(now)), why)

    def _pointers(self, r: Row) -> list[int]:
        """Its columns that hold a company's record id."""
        if r.listed:
            return [*_parents(r), *r.file.own_id]
        return list(r.file.columns.get("company_id", ())) if r.file.name in self.ours else []

    def _hold(self, r: Row, columns: Sequence[int]) -> None:
        for i in columns:
            for k in _ids(r.cells, i, r.file.name):
                if k:
                    self.holding[k].append(r)

    def _names(self, old: set[str], name: str, group: Sequence[str], why: str) -> None:
        """The same for a name in a list of several companies, or in a parent company's column. A name another company
        has too is left: it may mean that one."""
        if not self.naming or not name:
            return
        others = {" ".join(str(v.get("name") or "").split()) for k, v in self.values.items() if k not in group}
        old = old - others - {""}
        for r in self.naming if old else ():
            if (r.file.name, r.number) in self.out:
                continue
            for i in _parents(r):
                if " ".join(r.cells[i].split()) in old:
                    self._set(r, i, name, why)
            for i in () if r.listed else r.file.columns.get("name", ()):
                first, *rest = r.cells[i].split(";") if i < len(r.cells) else [""]
                now = [name if " ".join(x.split()) in old else x for x in rest]
                if now != rest:
                    self._set(r, i, ";".join(dict.fromkeys([first, *now])), why)

    def _fill(self, stay: Row, r: Row) -> None:
        """Empty cells of the row that stays take the values of the one taken out of the same file."""
        why = f"from row {r.number} of {r.file.name}, the same company"
        found = [(i, value) for i in range(len(r.file.header)) if (value := _cell(r, i)) and not _cell(stay, i)
                 and (_says_no(value) or self._agree(stay, r, i))
                 and not (i in r.file.own_id and r.record_id() != r.account)]  # fmt: skip
        for i, value in found:
            self._set(stay, i, value, why)

    @staticmethod
    def _agree(stay: Row, r: Row, i: int) -> bool:
        """The rows say the same wherever the one that stays says anything, in the columns that go with this one."""
        keys, signals = [squash(h) for h in r.file.header], _signals(stay)
        kin = {k for g in TOGETHER if g.search(keys[i]) for k, key in enumerate(keys) if g.search(key)
               and not (g is not TOGETHER[0] and SUMS.search(key))}  # fmt: skip
        kin |= signals if i in signals else set()
        return all(_tidy(_cell(stay, k)) in ("", _tidy(_cell(r, k))) for k in kin)

    def _dropped(self) -> Iterator[Change]:
        """What each row taken out said that the row that stays does not say in the end."""
        for r, stay in self.out.values():
            for i, said in enumerate(r.file.table[r.number - 1]):
                has = "".join(stay.cells[i : i + 1])
                if _says(r.file.header[i], said) and _tidy(said) != _tidy(has):
                    yield Change(r.file.name, r.number, i, r.file.header[i], said, has,
                                 f"row taken out: merged into row {stay.number} of {stay.file.name}",
                                 kept=False)  # fmt: skip

    def _set(self, r: Row, i: int, value: str, why: str) -> None:
        r.cells += [""] * (i + 1 - len(r.cells))
        if r.cells[i] == value:
            return
        key = r.file.name, r.number, i
        if (c := self.changes.get(key)) is None:
            self.changes[key] = Change(r.file.name, r.number, i, r.file.header[i], r.cells[i], value, why)
        else:
            c.after, c.why = value, f"{c.why}; {why}"
        r.cells[i] = value
        if i in (pointers := self._pointers(r)):
            self._hold(r, [i])
        if i in pointers and PARENT.search(squash(r.file.header[i])):
            self.naming.append(r)

    # --- the copies ---

    def tables(self) -> dict[str, tuple[list[list[str]], list[list[str]]]]:
        """Each file's clean copy, and the rows taken out of it under its own header."""
        now = {(r.file.name, r.number): r.cells for r in self.rows}
        out = {}
        for f in self.files:
            clean = [now.get((f.name, n), cells) for n, cells in enumerate(f.table, 1) if (f.name, n) not in self.out]
            gone = [cells for n, cells in enumerate(f.table, 1) if (f.name, n) in self.out]
            out[f.name] = clean, [list(f.header), *gone] if gone else []
        return out

    def list_of_changes(self) -> list[Change]:
        """Every change that is one, file by file and row by row: a cell set back to what it said is none,
        and a row taken out is kept as it was."""
        order = {f.name: n for n, f in enumerate(self.files)}
        changed = [c for c in self.changes.values() if c.before != c.after and (c.file, c.row) not in self.out]
        return sorted((*changed, *self._dropped()),
                      key=lambda c: (order[c.file], c.row, c.column))  # fmt: skip


def encoding(f: File) -> str:
    """How a clean copy is written: as Windows text when that is what the file was taken for, so letters read wrong are
    written back right, and otherwise UTF-8 with the mark that makes Excel read it so."""
    return "cp1252" if f.guessed_text else "utf-8-sig"


def write(table: Sequence[Sequence[str]], delimiter: str, encoding: str = "utf-8-sig") -> bytes:
    """A table as the bytes of a CSV file, every cell as it is."""
    out = io.StringIO(newline="")
    csv.writer(out, delimiter=delimiter).writerows(table)
    return out.getvalue().encode(encoding)


def table(raw: bytes, delimiter: str, encoding: str = "utf-8-sig") -> list[list[str]]:
    return list(csv.reader(io.StringIO(raw.decode(encoding), newline=""), delimiter=delimiter, strict=True))


def kept_whole(original: Sequence[Sequence[str]], clean: Sequence[Sequence[str]], gone: Sequence[Sequence[str]],
               changes: Mapping[tuple[int, int], tuple[str, str]], out: Sequence[int]) -> bool:  # fmt: skip
    """Whether nothing of the original is missing: each row is in the clean copy, in order, with every cell as it was
    or as the list of changes says; or it is among the rows taken out (their header first), cell for cell."""
    left, used = iter(clean), 0
    for n, cells in enumerate(original, 1):
        if n in out:
            continue
        now = next(left, None)
        if now is None or len(now) < len(cells):
            return False
        for i, value in enumerate(now):
            was = cells[i] if i < len(cells) else ""
            if value != was:
                if changes.get((n, i)) != (was, value):
                    return False
                used += 1
    rows = [list(original[n - 1]) for n in sorted(out)]
    return next(left, None) is None and used == len(changes) and rows == [list(r) for r in gone[1:]]


def read_again(before: Cleaner, files: Sequence[File], groups: Mapping[str, str]) -> tuple[
        set[str], set[str], list[tuple[Row, str]]]:  # fmt: skip
    """How the clean copies read when they are brought in again, by the company each row ends in: the approved merges
    that would not read as one company, every company that would be mixed up with another, or be split, though nobody
    said so, and each row nobody could place before that would now be about a company, with its name. `groups`: each
    merged company and the one it went into."""
    book, rows, _ = csv_files.link(files, Counter())
    now: dict[tuple[str, int], str] = {}
    shift = {f.name: _numbers(f, before.out) for f in before.files}
    for r in rows:
        now[r.file.name, shift[r.file.name][r.number - 1]] = r.account
    ends: dict[str, set[str]] = defaultdict(set)
    holds: dict[str, set[str]] = defaultdict(set)
    placed = []
    for r in before.rows:
        was, at = before.was[r.here], (r.file.name, r.number)
        if was in before.book.companies and at not in before.out:
            root = groups.get(was, was)
            ends[root].add(now[at])
            holds[now[at] or root].add(root)
        elif was not in before.book.companies and at not in before.out and now[at] in book.companies:
            v = book.companies[now[at]].values
            placed.append((r, " ".join(str(x) for x in (v.get("name"), v.get("domain")) if x)))

    def alike(keys: set[str]) -> bool:
        """Two files that each list the company, with one name and website: whoever names it finds the first."""
        known = {tuple(book.companies[k].values.get(f) if k in book.companies else None for f in ("name", "domain"))
                 for k in keys}  # fmt: skip
        return len(known) == 1 and None not in known.pop()

    # "": it could be one of several. A company nobody merged must stay the one it was.
    merged = set(groups.values())
    loose = {root for root, to in ends.items() if "" in to or (len(to) > 1 and not (root in merged and alike(to)))}
    mixed = {root for roots in holds.values() if len(roots) > 1 for root in roots}
    return loose & merged, mixed | (loose - merged), placed


def _numbers(f: File, out: Mapping[tuple[str, int], object]) -> list[int]:
    """The original row number of each row of the clean copy."""
    return [n for n in range(1, len(f.table) + 1) if (f.name, n) not in out]


def unfit(name: str, value: str) -> str | None:
    """Why a typed value can't go in this field, or None."""
    if len(value) > wb.MAX_TEXT or re.search(r"[\x00-\x1f\x7f]", value):
        return "it is too long, or has a line break in it"
    if value[:1] in wb.FORMULA_START or _empty(value):
        return "a spreadsheet would run it as a formula, or it says there is no value"
    if name == "website" and not crm.own_site(value):
        return "that is not a company's own website"
    if name == "email" and csv_files.one_address(value) != value:
        return "that is not one email address"
    if name == "employees" and crm.whole(csv_files.headcount(value)) is None:
        return "that is not a number of people"
    if name == "amount" and crm.whole(csv_files.money(value)) is None:
        return "that is not an amount"
    if name == "name" and ";" in value:
        return "a name can't have a semicolon in it: it would read as two companies"
    return None


def _empty(cell: str) -> bool:
    return not cell.strip() or cell.strip().lower() in EMPTY


def _cell(r: Row, i: int) -> str:
    """What a cell says, "" when that is nothing. `unknown` is something under a header about consent: nobody may be
    contacted on it."""
    return "" if i >= len(r.cells) or not _says(r.file.header[i], r.cells[i]) else r.cells[i]


def _says(header: str, cell: str) -> bool:
    return not _empty(cell) or _refuses(squash(header), cell, "")


def _several(r: Row, cell: str) -> bool:
    """Whether a company cell lists several, as HubSpot writes `Acme;Birch` on a person's row."""
    return ";" in cell and not r.listed


def _tidy(cell: str) -> str:
    return " ".join(cell.split()).casefold()


def _is_deal(r: Row) -> bool:
    return "deals" in r.file.has and ("contacts" not in r.file.has or bool(r.get("stage") or r.get("amount")))


def _named(r: Row, headers: Sequence[str]) -> str:
    keys = [squash(h) for h in r.file.header]
    return next((v for h in headers if h in keys and (i := keys.index(h)) < len(r.cells)
                 and (v := " ".join(r.cells[i].split()))), "")  # fmt: skip


def _person(r: Row) -> str:
    """Whose row it is: a name, an address, or both."""
    first, last = _named(r, ("firstname",)), _named(r, ("lastname",))
    names = [n for n in csv_send.NAMES if n != "name" or not (set(r.file.columns.get("name", ())) & {
        i for i, h in enumerate(r.file.header) if squash(h) == "name"})]  # fmt: skip
    name = f"{first} {last}".strip() or _named(r, names)
    mail = csv_files.first_email(r) or ""
    return f"{name} ({mail})" if name and mail else name or mail


def _ids(cells: Sequence[str], i: int, file: str) -> list[str | None]:
    """The record ids in a cell, which may hold several."""
    return [csv_files.clean_id(x.strip() or None, file) for x in "".join(cells[i : i + 1]).split(";")]


def _parents(r: Row) -> Iterator[int]:
    """Its columns that name a parent company."""
    if not r.listed:
        return
    for i, h in enumerate(r.file.header[: len(r.cells)]):
        if PARENT.search(squash(h)):
            yield i


def _signals(r: Row) -> set[int]:
    return {i for f in (*fieldmap.SIGNALS.values(), "signal_source", "signal_confirmed")
            for i in r.file.columns.get(f, ())}  # fmt: skip


def _says_no(value: str) -> bool:
    """A cell that says not to contact them, or not to call, by itself, under any header."""
    return bool(csv_send.SAYS_SO.match(squash(value)) or LEAVE.search(re.sub(r"[\W_]+", " ", value.lower())))


def _no(r: Row, i: int, value: str) -> bool:
    """Whether this cell says not to contact them."""
    return _refuses(squash(r.file.header[i]), value, "") or _says_no(value)


def _names_differ(rows: Sequence[Row]) -> bool:
    """Whether the rows of a companies file with one record id are about two companies."""
    names = [r.get("name") or "" for r in rows if r.listed]
    return any(n != names[0] and not (names[0] and n and dedupe.same_name(names[0], n)) for n in names[1:])


def _refuses(key: str, theirs: str, mine: str) -> bool:
    """Whether this column says who may not be contacted, theirs says so, and mine does not."""
    if not (NO_HEADER.search(key) or csv_send.OPT_IN.search(key)):
        return False
    return csv_send.holds(key, theirs, NO_HEADER) and not csv_send.holds(key, mine, NO_HEADER)


def _raw_id(r: Row, clean: str) -> str:
    return next(r.cells[i].strip() for i in r.file.own_id if i < len(r.cells)
                and csv_files.clean_id(r.cells[i].strip() or None, r.file.name) == clean)  # fmt: skip


def lines(changes: Sequence[Change]) -> list[tuple[Any, ...]]:
    return [(c.file, c.row, c.header, c.before, c.after, c.why) for c in changes]
