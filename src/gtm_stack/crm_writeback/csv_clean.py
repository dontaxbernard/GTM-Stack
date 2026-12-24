"""Clean copies of a business's CSV files, from the answers a person gave. The files themselves are only read.

A clean copy is the file as it was, cell for cell and row for row, but for these changes, each kept as a `Change`:

- **A correction** writes the approved value over the one the person saw, or into the cells that were empty.
- **Two companies that are one**: the rows about the one merged away take the kept company's name, website and record
  id. Where a companies file lists both, only one row stays. It keeps its own values and takes the other's for cells it
  has empty; the other row is taken out whole, into a file of its own. A person's or a deal's row is never taken out.

What doesn't fill an empty cell: half of an address, an amount in what may be another currency, or a signal beside
another signal's source, since the parts belong together. A "do not call" or an opt-out on either row is kept.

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
            re.compile(r"currency|revenue|amount|value|arr|mrr|budget|price|spend"))  # fmt: skip
PARENT = re.compile(r"parent")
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
        source = FIELDS[obj][name]
        for r in rows:
            for i in r.file.columns.get(source, ()):
                if i < len(r.cells) and not _empty(r.cells[i]):
                    raw = r.cells[i]
                    return " ".join((r.company() or "").split()) if name == "name" and _several(r, raw) else raw
        return "" if any(self._room(obj, r, name) is not None for r in rows) else None

    def _room(self, obj: str, r: Row, name: str) -> int | None:
        """The column a missing value goes in on this row."""
        i = next(iter(r.file.columns.get(FIELDS[obj][name], ())), None)
        if i is None or (obj == "accounts" and not r.listed and name in ("country", "owner")
                         and not COMPANYS.search(squash(r.file.header[i]))):  # fmt: skip
            return None
        return i

    def correct(self, obj: str, rid: str, name: str, was: str, value: str) -> str | None:
        """Write one approved value. Returns why not, when it can't be."""
        rows = self.by.get(rid, []) if obj == "accounts" else [r for r in [self.at.get(rid)] if r is not None]
        if (why := unfit(name, value)) is not None:
            return why
        if not rows or self.current(obj, rows, name) != was:
            return "the file doesn't say what the list said"
        source, why = FIELDS[obj][name], "corrected" if was else "filled in"
        for r in rows:
            if not was:
                if (room := self._room(obj, r, name)) is not None:
                    self._set(r, room, value, why)
                continue
            for i in r.file.columns.get(source, ()):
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
        for key in group:
            for r in self.by[key]:
                for i in _parents(r):
                    if any(k != key and self._means(r, i, k) for k in group):
                        return "one is the other's parent company"
        stay, taken = self._sides(group)
        for r in taken:
            columns = {squash(h) for h in stay.file.header} if stay else set()
            if any(_refuses(squash(h), v, "") for h, v in zip(r.file.header, r.cells, strict=False)
                   if squash(h) not in columns and not _empty(v)):  # fmt: skip
                return "one says not to contact them, and the file the other is in has no column for that"
        return None

    def _sides(self, group: Sequence[str]) -> tuple[Row | None, list[Row]]:
        """The row of a companies file that stays, and the ones that are taken out."""
        listed = [r for key in group for r in self.by[key] if r.listed]
        stay = listed[0] if listed else None
        return stay, [r for r in listed if stay is not None and r.account != stay.account]

    def _means(self, r: Row, i: int, key: str) -> bool:
        """Whether a cell names this company, by its record id or its exact name."""
        said = " ".join(r.cells[i].split())
        return bool(said) and (csv_files.clean_id(said, r.file.name) == key or said == " ".join(
            str(self.book.companies[key].values.get("name") or "").split()))  # fmt: skip

    def merge(self, keep: str, gone: Sequence[str]) -> None:
        """Make one company of these."""
        group = [keep, *gone]
        stay, taken = self._sides(group)
        old_names = {" ".join(str(self.values[k].get("name") or "").split()) for k in gone}
        name, site = (next((v for k in group if (v := self.values[k].get(f))), None) for f in ("name", "domain"))
        why = f"merged into {self.label(keep) or keep}"
        for r in taken:
            assert stay is not None  # nosec B101 - a row is taken out only because another stays
            self._fill(stay, r)
            self.out[r.file.name, r.number] = r, stay
        for key in group:
            for r in self.by[key]:
                if (r.file.name, r.number) in self.out:
                    continue
                for field, value in (("name", name), ("domain", site)):
                    # The kept company's own rows only gain what it had nowhere.
                    if value and (key != keep or not self.values[keep].get(field)):
                        self._rename(r, field, str(value), why, only_empty=key == keep)
        self._point(group, taken, stay, why)
        self._names(old_names - {str(name)}, str(name or ""), group, why)
        self.values[keep] |= {f: v for f, v in (("name", name), ("domain", site)) if v}
        for key in gone:
            self.by[keep] += self.by.pop(key)
            del self.values[key]

    def _rename(self, r: Row, field: str, value: str, why: str, *, only_empty: bool) -> None:
        """Give a row the kept company's name or website, in every column that held the old one."""
        columns = r.file.columns.get(field, ())
        filled = [i for i in columns if i < len(r.cells) and not _empty(r.cells[i])]
        if not filled:
            for i in columns[:1]:
                self._set(r, i, value, why)
        elif not only_empty:
            old = r.get(field) if field == "domain" or r.listed else r.company()
            for i in filled:
                first, *rest = r.cells[i].split(";") if field == "name" and _several(r, r.cells[i]) else [r.cells[i]]
                if first.strip() == old:
                    self._set(r, i, ";".join([value, *rest]), why)

    def _point(self, group: Sequence[str], taken: Sequence[Row], stay: Row | None, why: str) -> None:
        """Rows that name a company by the record id of a row that is gone now name the one that stays."""
        if stay is not None:
            to = stay.record_id() if stay.record_id() == stay.account else None
            old = {r.account for r in taken} - {to}  # one with no id of its own goes by its row, which no cell says
        else:  # no file lists them: the id is the one the kept company's own rows carry, or the first there is
            ids = [k for k in group if any(csv_files.company_id(r) == k for r in self.by[k])]
            to, old = ids[0] if ids else None, set(ids[1:])
        if to is None or not old:
            return
        raw = _raw_id(stay, to) if stay is not None else next(
            v for r in self.by[to] if csv_files.company_id(r) == to
            and (v := (r.get("company_id") or "").split(";")[0].strip()))  # fmt: skip
        for r in self.rows:
            if (r.file.name, r.number) in self.out:
                continue
            if r.listed:
                for i in _parents(r):
                    if csv_files.clean_id(r.cells[i].strip() or None, r.file.name) in old:
                        self._set(r, i, raw, why)
            else:
                held = {i: "".join(r.cells[i : i + 1]).split(";") for i in r.file.columns.get("company_id", ())}
                known = {i: [csv_files.clean_id(x.strip() or None, r.file.name) for x in held[i]] for i in held}
                # They are these files' own, not another tool's, when one of them is what put the row in its company.
                if not any(self.was[r.here] in k for k in known.values()):
                    continue
                for i in held:
                    now = [raw if k in old else x for k, x in zip(known[i], held[i], strict=True)]
                    if now != held[i]:
                        self._set(r, i, ";".join(dict.fromkeys(now)), why)

    def _names(self, old: set[str], name: str, group: Sequence[str], why: str) -> None:
        """The same for a name in a list of several companies, or in a parent company's column. A name another company
        has too is left: it may mean that one."""
        others = {" ".join(str(v.get("name") or "").split()) for k, v in self.values.items() if k not in group}
        old = old - others - {""}
        for r in self.rows if old and name else ():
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
        """Empty cells of the row that stays take the other row's values, column by column, by header."""
        why = f"from row {r.number} of {r.file.name}, the same company"
        mine, theirs = _by_header(stay), _by_header(r)
        own, signals = {stay.file.header[i] for i in stay.file.own_id}, _signals(stay)

        def cell(row: Row, i: int) -> str:
            return "" if i >= len(row.cells) or _empty(row.cells[i]) else row.cells[i]

        def agree(key: tuple[str, int]) -> bool:
            """The rows say the same wherever the one that stays says anything, in the columns that go with this one."""
            kin = {k for g in TOGETHER if g.search(key[0]) for k in mine if g.search(k[0])}
            if mine[key] in signals:
                kin |= {k for k, i in mine.items() if i in signals}
            return all(_tidy(cell(stay, mine[k])) in ("", _tidy(cell(r, theirs[k])) if k in theirs else "")
                       for k in kin)  # fmt: skip

        found = []
        for key, i in theirs.items():
            value = cell(r, i)
            if not value:
                continue
            here = mine.get(key) if key[0] else None  # a column with no header could be about anything
            has = cell(stay, here) if here is not None else ""
            if here is not None and _refuses(key[0], value, has):
                found.append((here, value))  # someone who said no said it to both
            elif here is not None and not has and agree(key) and not (
                    stay.file.header[here] in own and r.record_id() != r.account):  # fmt: skip
                found.append((here, value))
        for here, value in found:
            self._set(stay, here, value, why)

    def _dropped(self) -> Iterator[Change]:
        """What each row taken out said that the row that stays does not say in the end."""
        for r, stay in self.out.values():
            mine = _by_header(stay)
            for key, i in _by_header(r).items():
                said = r.file.table[r.number - 1][i : i + 1]
                here = mine.get(key) if key[0] else None
                has = "".join(stay.cells[here : here + 1]) if here is not None else ""
                if said and not _empty(said[0]) and _tidy(said[0]) != _tidy(has):
                    yield Change(r.file.name, r.number, i, r.file.header[i], said[0], has,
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


def write(table: Sequence[Sequence[str]], delimiter: str) -> bytes:
    """A table as the bytes of a CSV file: UTF-8 with the mark that makes Excel read it so, every cell as it is."""
    out = io.StringIO(newline="")
    csv.writer(out, delimiter=delimiter).writerows(table)
    return out.getvalue().encode("utf-8-sig")


def table(raw: bytes, delimiter: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), delimiter=delimiter, strict=True))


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


def read_again(before: Cleaner, files: Sequence[File], groups: Mapping[str, str]) -> tuple[set[str], set[str]]:
    """How the clean copies read when they are brought in again, by the company each row ends in: the approved merges
    that would not read as one company, and every company that would be mixed up with another, or be split, though
    nobody said so. `groups`: each merged company and the one it went into."""
    _, rows, _ = csv_files.link(files, Counter())
    now: dict[tuple[str, int], str] = {}
    shift = {f.name: _numbers(f, before.out) for f in before.files}
    for r in rows:
        now[r.file.name, shift[r.file.name][r.number - 1]] = r.account
    ends: dict[str, set[str]] = defaultdict(set)
    holds: dict[str, set[str]] = defaultdict(set)
    for r in before.rows:
        was, at = before.was[r.here], (r.file.name, r.number)
        if was in before.book.companies and at not in before.out:
            root = groups.get(was, was)
            ends[root].add(now[at])
            holds[now[at] or root].add(root)
    loose = {root for root, to in ends.items() if len(to) > 1 or "" in to}  # "": it could be one of several
    mixed = {root for roots in holds.values() if len(roots) > 1 for root in roots}
    merged = set(groups.values())
    return loose & merged, mixed | (loose - merged)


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


def _by_header(r: Row) -> dict[tuple[str, int], int]:
    """Its columns by header, and which one of that name: a file can have two called Notes."""
    seen: Counter[str] = Counter()
    out = {}
    for i, h in enumerate(r.file.header):
        key = squash(h)
        out[key, seen[key]] = i
        seen[key] += 1
    return out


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


def _refuses(key: str, theirs: str, mine: str) -> bool:
    """Whether this column says who may not be contacted, theirs says so, and mine does not."""
    if csv_send.OPT_OUT.search(key) or re.search(r"donotc|dontc|^dn[ce]$|donotphone", key):
        return crm.refused(theirs) and not crm.refused(mine)
    if csv_send.OPT_IN.search(key):
        return not csv_send.YES.fullmatch(theirs.strip().lower()) and bool(
            not mine or csv_send.YES.fullmatch(mine.strip().lower()))  # fmt: skip
    return False


def _raw_id(r: Row, clean: str) -> str:
    return next(r.cells[i].strip() for i in r.file.own_id if i < len(r.cells)
                and csv_files.clean_id(r.cells[i].strip() or None, r.file.name) == clean)  # fmt: skip


def lines(changes: Sequence[Change]) -> list[tuple[Any, ...]]:
    return [(c.file, c.row, c.header, c.before, c.after, c.why) for c in changes]
