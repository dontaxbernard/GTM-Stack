"""Stress for the cleanup of CSV files: made-up files, random answers, and what must hold whatever they are.

    PYTHONPATH=src:. python -m tests.crm_writeback.csv_stress --runs 10000 [--seed 0] [--whole]

A run is one cleanup from start to end: random files are written and read, companies are merged and values corrected as
random answers say, the clean copies are written, and they are read back and checked by `broken`, which works from the
bytes of the original and the clean files and shares no code with the cleaner. With `--whole` a run goes through the
real import, lists, plan, two confirmations and saved folder instead (slower). Seeded: one seed is always the same run.
"""

from __future__ import annotations

import argparse
import csv
import io
import random
import re
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gtm_stack import crm
from gtm_stack.cli import crm_import
from gtm_stack.crm import csv_files
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm_writeback import WritebackError, csv_clean, csv_desk, worklist

FIELDS = fieldmap.DEFAULTS["csv"]
NAMES = ("Acme", "Acme Inc", "ACME", " Acme ", "Birch", "Birch LLC", "Cedar & Co", "Cédar", "Dove, Ltd", 'E"lm', "Fir\nTree",
         "Acme;Birch", "=Gum", "-", "N/A", "", "株式会社", "Holly")  # fmt: skip
SITES = ("acme.example", "www.acme.example", "https://acme.example/about", "acme.test", "birch.example", "cedar.example",
         "gmail.com", "linkedin.com/company/acme", "", "", "n/a", "dove.example", "not a site")  # fmt: skip
WORDS = ("", "", "Software", "software", " Software", "Retail", "USA", "United States", "Austin", "Boston", "78701", "x;y",
         "=1+1", "+1 212-555-0101", "'quoted", "a\r\nb", "tab\there", "pipe|bar", "N/A", "0", "$1,200", "EUR", "yes", "no",
         "2026-01-02", "unknown", "Łódź", "Köln", "Ромашка", "Do not contact - legal",
         "Do not call", "DNC", "Asked us to stop")  # fmt: skip
SAID = ("yes", "no", "", "TRUE", "x", "false", "asked by phone", "unknown", "none", "-")
COMPANY = ("Industry", "Country", "Company Country", "Number of Employees", "Company Owner", "Phone", "Billing Street",
           "Billing City", "Annual Revenue", "Currency", "Do Not Contact", "Unsubscribed", "Email Opt In", "Notes",
           "Parent Company ID", "Parent Company", "Funding Date", "Signal Source", "", "Notes", "Main Contact",
           "Order No", "Status", "Decision Maker", "Product", "Lead Status")  # fmt: skip
PERSON = ("Job Title", "Website URL", "First Name", "Last Name", "Industry", "Country", "Owner", "Notes", "Do Not Call")
DEAL = ("Amount", "Close Date", "Currency", "Owner", "Notes")
BOX = Path("/dev/shm") if Path("/dev/shm").is_dir() else Path(tempfile.gettempdir())  # nosec B108
Table = list[list[str]]


@dataclass
class Made:
    """One run's files, and what a person answered."""

    tables: dict[str, Table]
    raw: dict[str, bytes]
    encodings: dict[str, str] = field(default_factory=dict)  # what each file is really written in
    delimiters: dict[str, str] = field(default_factory=dict)
    merges: list[tuple[str, str]] = field(default_factory=list)  # asked for
    done: dict[str, str] = field(default_factory=dict)  # merged away -> kept
    fixes: list[tuple[str, str, str, str, str]] = field(default_factory=list)  # object, id, field, was, value

    def group(self) -> dict[str, str]:
        """Every company of a merge, with the one it is now."""
        return {k: root for gone, root in self.done.items() for k in (gone, root)}


def _id(r: random.Random) -> str:
    return r.choice(("1", "2", "3", "4", "5", "6", "7", "2.0", "001000000000001", "001000000000001AAA", ""))


def _rows(r: random.Random, kind: str) -> Table:
    """A file of one kind, with some of the mess a real export has."""
    if kind == "companies":
        head = [r.choice(("Record ID", "Company ID"))] * (r.random() < 0.7) + ["Company Name"] * (r.random() < 0.95)
        head += [r.choice(("Website", "Company Domain Name"))] * (r.random() < 0.85) + ["Domain"] * (r.random() < 0.1)
        head = head or ["Company Name"]
        if not {"Company Name", "Website", "Company Domain Name", "Domain"} & set(head):
            head.append("Company Name")
        head += r.sample(COMPANY, r.randint(0, 7))
    else:
        head = ["Email"] * (kind == "people" and r.random() < 0.9)
        head += (["First Name", "Last Name"] if kind == "people" and "Email" not in head else [])
        head += ["Associated Company IDs"] * (r.random() < 0.6) + ["Associated Company"] * (r.random() < 0.8)
        head += ["Company ID"] * (r.random() < 0.1) + ["Company Website"] * (r.random() < 0.6)
        head += ["Deal Name", "Deal Stage"] * (kind == "deals" or r.random() < 0.15)
        extra = PERSON if kind == "people" else DEAL
        head += [h for h in r.sample(extra, r.randint(0, 4)) if h not in head]
    out = [head]
    for _ in range(r.randint(1, 7)):
        out.append([_cell(r, h) for h in head])
    for _ in range(r.random() < 0.3):  # a repeat
        out.append(list(r.choice(out[1:])))
    for row in out[1:]:
        while r.random() < 0.05 and len(row) > 1:  # a spreadsheet drops trailing empty cells
            row.pop()
    if r.random() < 0.1:
        out.insert(r.randint(1, len(out)), [])
    if r.random() < 0.05:
        out.insert(r.randint(1, len(out)), [""] * len(head))
    if r.random() < 0.07:
        out.append(["Generated by: someone"])
    if r.random() < 0.08:
        out.append([*r.choice((["x"] * len(head), [_cell(r, h) for h in head])), "more cells than the header"])
    if r.random() < 0.07:
        out.insert(0, ["My list"])
    return out


def _cell(r: random.Random, header: str) -> str:
    if header in ("Record ID", "Company ID", "Parent Company ID"):
        return _id(r)
    if header == "Associated Company IDs":
        return ";".join(_id(r) for _ in range(r.choice((1, 1, 1, 2, 3))))
    if header in ("Company Name", "Parent Company"):
        return r.choice(NAMES)
    if header == "Associated Company":
        return ";".join(r.choice(NAMES) for _ in range(r.choice((1, 1, 1, 2))))
    if header in ("Website", "Company Domain Name", "Domain", "Company Website"):
        return r.choice(SITES)
    if header == "Email":
        at = r.choice(("acme.example", "birch.example", "cedar.example", "gmail.com"))
        return r.choice((f"{r.choice('abcde')}@{at}", f"{r.choice('abcde')}@{at}", "", "Ana <ana@acme.example>", "ana ruiz@x"))
    if header in ("Do Not Contact", "Unsubscribed", "Email Opt In", "Do Not Call"):
        return r.choice(SAID)
    if header == "Funding Date":
        return r.choice(("2026-03-04", "", "2026-13-01"))
    if header == "Deal Stage":
        return r.choice(("open", "Open", "Closed Won", ""))
    return r.choice(WORDS)


def files(r: random.Random) -> Made:
    kinds = r.choice((["companies"], ["companies", "people"], ["companies", "people", "deals"], ["people"],
                      ["people", "deals"], ["companies", "companies", "people"], ["companies", "companies"]))  # fmt: skip
    made = Made({}, {})
    for n, kind in enumerate(kinds):
        name, table = f"{kind}-{n}.csv", _rows(r, kind)
        encoding = r.choice(("utf-8", "utf-8", "utf-8", "utf-8-sig", "utf-16", "cp1252", "cp1250", "cp1251",
                             "mac_roman", "one bad byte"))  # fmt: skip
        if encoding == "one bad byte":  # the rest is UTF-8
            table[-1] = [*table[-1][:-1], *(c + "\udcf6" for c in table[-1][-1:])]
        elif not encoding.startswith("utf"):
            table = [[c.encode(encoding, "ignore").decode(encoding) for c in row] for row in table]
        made.encodings[name] = "utf-8" if encoding == "one bad byte" else encoding
        made.delimiters[name] = r.choice(",,,;\t|") if max(map(len, table)) > 1 else ","
        out = io.StringIO(newline="")
        csv.writer(out, delimiter=made.delimiters[name], lineterminator=r.choice(("\r\n", "\n")),
                   quoting=r.choice((csv.QUOTE_MINIMAL, csv.QUOTE_ALL))).writerows(table)  # fmt: skip
        made.raw[name] = out.getvalue().encode(made.encodings[name], "surrogateescape")
        made.tables[name] = table
    return made


def read(folder: Path, raw: dict[str, bytes]) -> list[csv_files.File]:
    out = []
    for name, data in raw.items():
        (folder / name).write_bytes(data)
        out.append(csv_files.read(folder / name, fieldmap.Mapping_("csv", dict(FIELDS))))
    return out


TYPED = {"name": ("Acme", "New Name"), "website": ("acme.example", "new.example"), "employees": ("40",),
         "email": ("new@acme.example",), "amount": ("900",)}  # fmt: skip


def answer(r: random.Random, made: Made, c: csv_clean.Cleaner) -> None:
    """Say yes to random pairs and random values, likely ones and foolish ones, and carry them out."""
    for obj, fields in csv_clean.FIELDS.items():
        known = list(c.records(obj).items())
        for rid, (_, rows) in r.sample(known, min(len(known), r.randint(0, 3))):
            name = r.choice(list(fields))
            was = c.current(obj, rows, name)
            value = r.choice(TYPED.get(name, ("Typed value", "Retail")))
            if was is not None and c.correct(obj, rid, name, was, value) is None:
                made.fixes.append((obj, rid, name, was, value))
    keys = list(c.values)
    gone: set[str] = set()
    kept: dict[str, list[str]] = {}
    for _ in range(r.randint(0, 3)):
        if len(keys) < 2:
            break
        keep, merge = r.sample(keys, 2)
        if {keep, merge} & gone or merge in kept or merge in {f[1] for f in made.fixes}:
            continue
        made.merges.append((keep, merge))
        names = tuple(str(c.book.companies[k].values.get("name") or "") for k in (keep, merge))
        if c.cannot(keep, merge, kept.get(keep, []), (names[0], names[1])) is None:
            kept.setdefault(keep, []).append(merge)
            gone.add(merge)
    for keep, some in kept.items():
        c.merge(keep, some)
        made.done |= dict.fromkeys(some, keep)


def parse(made: Made, name: str, raw: bytes) -> Table:
    """A file's cells by the generator's own knowledge of what it is written in. A clean copy keeps that, except that
    any kind of UTF comes back as UTF-8."""
    encoding = made.encodings[name]
    if encoding == "utf-16" and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-8-sig"
    text = raw.decode("utf-8-sig" if encoding == "utf-8" else encoding, "surrogateescape")
    if not encoding.startswith("utf") and raw.startswith(b"\xef\xbb\xbf"):  # nothing in it but plain letters
        text = raw.decode("utf-8-sig")
    return list(csv.reader(io.StringIO(text, newline=""), delimiter=made.delimiters[name], strict=True))


def really(made: Made, name: str, said: str) -> str:
    """What the product's reading of a cell really says."""
    encoding = made.encodings[name]
    try:
        made.raw[name].decode("utf-16" if encoding == "utf-16" else "utf-8")
        return said  # it could be read as what it is
    except UnicodeDecodeError:
        pass
    try:
        return said.encode("cp1252").decode(encoding, "surrogateescape")
    except UnicodeEncodeError:  # typed, or from another file: the copy itself could not hold it
        return said


def _no(header: str, value: str) -> bool:
    said = value.strip().lower()
    if "\udcf6" in said:  # in a column that says who said no, a word nobody can read is a no
        return header in ("Do Not Contact", "Unsubscribed", "Email Opt In")
    if header in ("Do Not Contact", "Unsubscribed"):
        return said not in ("", "no", "n", "false", "0", "n/a", "none", "-")
    return header == "Email Opt In" and said in ("no", "false", "asked by phone", "unknown", "none", "n/a", "-")


@dataclass
class Left:
    """What one run of the cleaner left, as text and row numbers."""

    before: dict[str, Table]
    clean: dict[str, Table]
    gone: dict[str, Table]  # rows taken out, their header first
    out: set[tuple[str, int]]  # and which they were
    listed: list[tuple[str, ...]]  # the list of changes
    links: dict[tuple[str, int], str]  # each row's company before
    again: dict[tuple[str, int], str]  # and in the clean copies, read again
    alike: dict[str, tuple[str, str]]  # each company's name and website then
    companies: set[tuple[str, int]]  # the rows of files that list companies
    names: dict[str, str]  # every company's name before
    sites: dict[str, str]  # and website
    doubts: tuple[set[str], set[str], list[tuple[csv_files.Row, str]]]
    unsaid: list[str]
    unplaced: set[tuple[str, int]]  # rows that fit no company, or several

    def __post_init__(self) -> None:
        self.heads = {f: next(x for x in t if x[:1] != ["My list"]) for f, t in self.before.items()}
        self.at: dict[tuple[str, int], list[str]] = {}  # each row that stays, as it is now
        self.now: dict[tuple[str, int], tuple[str, int]] = {}  # and where
        for f, rows in self.before.items():
            stay = [n for n in range(1, len(rows) + 1) if (f, n) not in self.out]
            for m, (n, row) in enumerate(zip(stay, self.clean[f], strict=False), 1):
                self.at[f, n], self.now[f, n] = row, (f, m)

    def cells(self, f: str, n: int, *, was: bool = False) -> list[tuple[str, str]]:
        """A row's cells by header; the ones a short row leaves off are empty."""
        row = self.before[f][n - 1] if was else self.at[f, n]
        return list(zip(self.heads[f], [*row, *[""] * (len(self.heads[f]) - len(row))], strict=False))


ID = ("Record ID", "Company ID")
ADDRESS = ("Billing Street", "Billing City", "Country", "Company Country")
SITE = ("Website", "Domain", "Company Domain Name", "Company Website")
FACTS = (*ID, *SITE, *ADDRESS, "Company Name", "Industry", "Number of Employees", "Company Owner", "Parent Company",
         "Parent Company ID")  # fmt: skip
CRMS = (*FACTS, "Phone", "Currency", "Annual Revenue", "Funding Date", "Signal Source", "Lead Status")  # what a CRM keeps of a company
PARTS = ("Main Contact", "Phone", "Currency", "Annual Revenue", "Status", "Lead Status", "Funding Date", "Signal Source",
         "Email Opt In", "Do Not Contact", "Unsubscribed")  # cells that mean something only with another  # fmt: skip
FORMS = re.compile(r"\b(inc|llc|ltd|co)\b|[^\w&]")


def _plain(name: str) -> str:
    return " ".join(FORMS.sub(" ", name.casefold()).split())


def _host(site: str) -> str:
    said = re.sub(r"[^ -~]|^(https?://)?(www\.)?", "", site.strip().lower())  # and without a byte nobody can read
    return re.split(r"[/?#]", said)[0]


def _same_id(cell: str) -> str:
    """A record id as a reader takes it: `2.0` is 2, and Salesforce's 15 and 18 characters are one id."""
    said = cell.strip().removesuffix(".0")
    return said[:15] if len(said) == 18 else said


def _said(cell: str) -> str:
    return "" if cell.strip().lower() in ("", *csv_files.EMPTY) else " ".join(cell.split())


def _marked(h: str, v: str) -> bool:
    return _no(h, v) or "asked us to" in v.lower() or v.lower().startswith("do not c") or v == "DNC"


def lost(made: Made, x: Left) -> Iterator[str]:
    """Anything of the originals that is neither in the clean copies nor told, and anything in them nobody gave."""
    said = {(f, int(n), h, a, b) for f, n, h, a, b, _ in x.listed}
    told = {(f, int(n), h, a) for f, n, h, a, _, _ in x.listed}
    typed = {v for *_, v in made.fixes}
    asked = {rid for _, rid, *_ in made.fixes}
    fixed = {(f, int(n), h) for f, n, h, _, _, why in x.listed if "corrected" in why}
    touched = set(made.done) | set(made.done.values()) | asked
    cells = [c for t in x.before.values() for row in t for c in row]
    held = {*cells, *(p.strip() for c in cells for p in c.split(";"))}
    for f, rows in x.before.items():
        taken = [n for n in range(1, len(rows) + 1) if (f, n) in x.out]
        if [rows[n - 1] for n in taken] != x.gone.get(f, [])[1:]:
            yield f"the rows taken out of {f} are not kept whole"
        if len(x.clean[f]) != len(rows) - len(taken):
            yield f"{f} has rows missing, or rows it did not have"
            return
    for (f, n), now in x.at.items():
        row, who = x.before[f][n - 1], x.links.get((f, n), "")
        if len(now) < len(row):
            yield f"a cell of row {n} of {f} is gone"
        for i, b in enumerate(now):
            a, header = row[i] if i < len(row) else "", x.heads[f][i] if i < len(x.heads[f]) else ""
            if a == b:
                continue
            if (f, n, header, a, b) not in said:
                yield f"row {n} of {f} changed and the list doesn't say so"
            if b not in typed and any(p.strip() not in held and p not in typed for p in [b, *b.split(";")][1:]):
                yield f"row {n} of {f} holds a value nobody gave"
            pointer = "ID" in header or "Company" in header
            if who not in touched and f"{f[:-4]}-row-{n}" not in asked and not pointer:
                yield f"row {n} of {f} changed and nobody asked"
            if (f, n) not in x.companies and header in ("Country", "Owner"):
                yield f"row {n} of {f}: a company's detail was written over a person's own"
            if (f, n) not in x.companies and who in made.done and _said(a) and (f, n, header) not in fixed and (
                    (header == "Associated Company" and ";" not in a and _plain(a) != _plain(x.names[who]))
                    or (header in (*SITE, "Website URL") and _host(a) != _host(x.sites[who]))):  # fmt: skip
                yield f"row {n} of {f}: a person's own {header} was written over"
            if (f, n) in x.companies and _said(a) and b not in typed and not (
                    pointer or _no(header, b) or header in SITE):  # fmt: skip
                yield f"row {n} of {f} lost what it said"
    group = made.group()
    shown = {_plain(x.names[k]) for k in (*made.done, *made.done.values())} | {""}
    lists = set()  # files that list something else than each company once
    for f in x.heads:
        ids = [next((_same_id(v) for h, v in x.cells(f, n, was=True) if h in ID and _said(v)), "")
               for g, n in x.companies if g == f]  # fmt: skip
        lists |= {f} if "" in ids or len(set(ids)) < len(ids) else set()
    for f, n in x.out:
        stays = [m for g, m in x.companies if g == f and (g, m) in x.at and group.get(x.links[g, m]) == group.get(x.links[f, n])]
        was = x.cells(f, n, was=True)
        if not stays or x.links[f, n] not in group:
            yield f"row {n} of {f} was taken out and no row of its file is that company"
        if any(h == "Company Name" and _plain(_said(v)) not in shown for h, v in was):
            yield f"row {n} of {f} was taken out, and its company was never shown"
        for i, (h, v) in enumerate(was):
            has = [x.at[f, m][i] if i < len(x.at[f, m]) else "" for m in stays]
            if _said(v) and _said(v).lower() not in (_said(y).lower() for y in has) and (f, n, h, v) not in told:
                yield f"what row {n} of {f} said is neither kept nor on the list"
            if h.rstrip(";|\t") not in (FACTS if f in lists else CRMS) and not _no(h, v) and _said(v) and _said(v).lower() not in (
                    _said(y).lower() for y in has) and not any(_no(h, y) for y in has):  # fmt: skip
                yield f"row {n} of {f} said something of its own and was taken out"
            if _marked(h, v) and not any(_marked(j, y) for m in stays for j, y in x.cells(f, m)):
                yield f"a no on row {n} of {f} is not in the clean file"


def left_behind(made: Made, x: Left) -> Iterator[str]:
    """What a merge should have done and did not, or did by half, though the clean copy lost nothing."""
    group = made.group()
    fixed = {rid for _, rid, *_ in made.fixes}
    members: dict[str, list[str]] = {}
    for k, root in group.items():
        members.setdefault(root, []).append(k)
    owned = {(h, _same_id(v)) for f, n in x.companies if (f, n) in x.at for h, v in x.cells(f, n) if h in ID}
    alive = {i for _, i in owned}
    ours_ids = {f for (f, n), k in x.links.items() if (f, n) not in x.companies for h, v in x.cells(f, n, was=True)
                if "ID" in h and _same_id(k) in map(_same_id, v.split(";"))}  # files that use these files' ids  # fmt: skip
    for root, some in members.items():
        ours = sorted((f, n) for f, n in x.companies if x.links[f, n] in some)
        stays = [r for r in ours if r in x.at]
        dead = {_same_id(k) for k in some if "-row-" not in k and any(x.links[r] == k for r in ours)} - alive
        named = next((x.names[k] for k in (root, *(m for m in made.done if m in some)) if x.names.get(k)), "")
        others = {n for k, n in x.names.items() if k not in some} | {v for *_, v in made.fixes}
        for (f, n) in x.at:
            listed, about = (f, n) in x.companies, x.links.get((f, n)) in some
            for h, cell in x.cells(f, n):
                if ((h == "Parent Company ID" and listed) or (about and f in ours_ids and h in ("Associated Company IDs", "Company ID"))) \
                        and dead & set(map(_same_id, cell.split(";"))):  # fmt: skip
                    yield f"row {n} of {f} still points to a record that is gone"
                if set(some) & fixed or not named:
                    continue
                old = {x.names[k] for k in some if k != root} - {named, ""} - others
                if h == "Parent Company" and listed and _said(cell) in old:
                    yield f"row {n} of {f} still names a parent company that is gone"
                if about and h == ("Company Name" if listed else "Associated Company") and ";" not in cell and x.links[f, n] != root \
                        and _said(cell) not in ("", named) and "\udcf6" not in cell and _plain(cell) == _plain(x.names[x.links[f, n]]):  # fmt: skip
                    yield f"row {n} of {f} still has the old name"
        for f, n in ours:
            for h, cell in x.cells(f, n, was=True):
                if h == "Parent Company ID" and any(k != x.links[f, n] and _same_id(cell) == _same_id(k) for k in some):
                    yield "a parent and its child were merged"
        no = {h for f, n in ours for h, v in x.cells(f, n, was=True) if _marked(h, v)}
        for f, n in stays:
            mine = x.cells(f, n)
            if no and not any(_marked(h, v) for h, v in mine) and not any(f"(row {n} of {f})" in u for u in x.unsaid):
                yield f"row {n} of {f} doesn't say no though another does, and nobody is told"
            first = next(m for k in [root, *(k for k in made.done if k in some)] for g, m in ours if g == f and x.links[g, m] == k)
            if n == first or set(some) & fixed or x.links[f, n] == x.links[f, first] or any(  # an id two companies have
                    h in ID and _said(v) and _same_id(v) != _same_id(x.links[f, j])
                    for j in (n, first) for h, v in x.cells(f, j, was=True)):  # fmt: skip
                continue
            into = {first, *(o for e, o in x.out if e == f and x.links[e, o] in some)}
            pairs = [(h, a, b) for j in into for (h, a), (_, b) in zip(
                x.cells(f, n, was=True), x.cells(f, j, was=True), strict=False)]  # fmt: skip
            if all((h in FACTS and not (_marked("", a) or _marked("", b))) or not _said(a) or not _said(b)
                   or _said(a).lower() == _said(b).lower() for h, a, b in pairs):  # fmt: skip
                if any(h in PARTS and _said(b) and not _said(a) for h, b, a in pairs):
                    continue  # there may be no room for this person beside the other one's phone
                yield f"rows {first} and {n} of {f} are one company and nothing keeps them two"
    skipped = [(f, n) for f, t in x.before.items() for n, row in enumerate(t, 1) if len(row) > len(x.heads[f])]
    for f, n in skipped:  # nobody can link such a row, so a merge may not leave it behind
        for h, cell in x.cells(f, n, was=True):
            for k in made.done:
                ids = (*ID, "Associated Company IDs", "Parent Company ID")
                if (x.names[k] and x.names[k] in map(_said, (cell, *cell.split(";")))) or (
                        h in ids and _same_id(k) in map(_same_id, cell.split(";"))):  # fmt: skip
                    yield f"row {n} of {f} can't be read and names a company that is gone"
    for f, at, h, _, _, why in x.listed:
        m = int(at)
        if (f, m) not in x.at or not why.startswith("from row") or _marked(h, dict(x.cells(f, m)).get(h, "")):
            continue
        theirs = x.cells(f, int(why.removeprefix("from row ").split(" of ")[0]), was=True) if f" of {f}," in why else []
        source, own = dict(theirs), dict(x.cells(f, m, was=True))
        for kin in (ADDRESS, ("Main Contact", "Phone")):  # one row's, never a street here and a city there
            if h in kin and any(_said(own.get(k, "")) and _said(own[k]).lower() != _said(source.get(k, "")).lower() for k in kin):
                yield f"row {m} of {f} has parts of two rows' {'address' if h in ADDRESS else 'people'}"


def next_time(made: Made, x: Left) -> Iterator[str]:
    """How it reads when it is brought in again."""
    group = made.group()
    ends: dict[str, set[str]] = {}
    for key, where in x.now.items():
        if who := x.links.get(key):
            ends.setdefault(group.get(who, who), set()).add(x.again.get(where, ""))
    merged = set(made.done.values())
    for root in merged:
        to = ends.get(root, set())
        one = len(to) == 1 or (len({x.alike.get(k) for k in to}) == 1 and all(x.alike.get(next(iter(to)), ("", ""))))
        if ("" in to or not one) and root not in x.doubts[0]:
            yield "a merge still reads as two companies, and nobody is told"
    told = {(r.file.name, r.number) for r, _ in x.doubts[2]}
    for key, where in x.now.items():
        if key in x.unplaced and x.again.get(where, "") in x.alike and key not in told:
            yield f"row {key[1]} of {key[0]} fit no company and does now, and nobody is told"
    roots = Counter(k for some in ends.values() for k in some)
    for root, some in ends.items():
        split = root not in merged and (len(some) > 1 or "" in some)
        if (split or any(roots[k] > 1 for k in some if k)) and root not in x.doubts[1]:
            yield "a company nobody merged reads differently, and nobody is told"


def run(seed: int, folder: Path, stats: Counter[str]) -> list[str]:
    r = random.Random(seed)  # nosec B311
    made = files(r)
    try:
        opened = read(folder, made.raw)
        c = csv_clean.Cleaner(opened)
    except crm.ImportFailed:
        stats["not readable"] += 1
        return []
    for f in opened:
        if f.delimiter != made.delimiters[f.name]:  # nearly all of it is one column, so nothing shows what parts it
            stats["taken for one column"] += 1
            made.delimiters[f.name] = f.delimiter
            made.tables[f.name] = parse(made, f.name, made.raw[f.name])
    links = {(x.file.name, x.number): x.account for x in c.rows if x.account in c.book.companies}
    companies = {(x.file.name, x.number) for x in c.rows if x.listed and x.account}
    said = {" ".join(x.split()): (f.name, " ".join(x.split())) for f in opened for row in f.table for c_ in row
            for x in (c_, *c_.split(";"))}  # fmt: skip
    names = {key: really(made, *said[n]) if (n := " ".join(str(v.values.get("name") or "").split())) else ""
             for key, v in c.book.companies.items()}  # fmt: skip
    sites = {key: str(v.values.get("domain") or "") for key, v in c.book.companies.items()}
    answer(r, made, c)
    tables, encoding = c.tables(), {f.name: csv_clean.encoding(f) for f in opened}
    copies, gone = ({f.name: csv_clean.write(t, f.delimiter, encoding[f.name]) for f in opened
                     if (t := tables[f.name][k])} for k in (0, 1))  # fmt: skip
    listed = [[str(x) for x in line] for line in csv_clean.lines(c.list_of_changes())]
    for f in opened:  # the product's own last check agrees
        kept = {(x.row, x.column): (x.before, x.after) for x in c.list_of_changes() if x.file == f.name and x.kept}
        out = [n for name, n in c.out if name == f.name]
        back = [csv_clean.table(some[f.name], f.delimiter, encoding[f.name]) if f.name in some else []
                for some in (copies, gone)]  # fmt: skip
        if not csv_clean.kept_whole(f.table, back[0], back[1], kept, out):
            return ["the product's own check refuses the copy"]
    try:
        reread = read(folder, copies)
    except crm.ImportFailed as err:
        return [f"a clean copy can't be read: {err}"]
    book, rows, _ = csv_files.link(reread, Counter())
    left = Left(
        before=made.tables, clean={n: parse(made, n, raw) for n, raw in copies.items()},
        gone={n: parse(made, n, raw) for n, raw in gone.items()}, out=set(c.out),
        listed=[(x[0], x[1], *(really(made, x[0], v) for v in x[2:5]), x[5]) for x in listed], links=links,
        again={(x.file.name, x.number): x.account for x in rows},
        alike={k: (str(v.values.get("name") or ""), str(v.values.get("domain") or "")) for k, v in book.companies.items()},
        companies=companies, names=names, sites=sites, doubts=csv_clean.read_again(c, reread, made.done), unsaid=c.unsaid,
        unplaced={(x.file.name, x.number) for x in c.rows} - set(links))  # fmt: skip
    stats["merges"] += len(made.done)
    stats["merges refused"] += len(made.merges) - len(made.done)
    stats["values corrected"] += len(made.fixes)
    stats["rows taken out"] += len(left.out)
    stats["files not in UTF-8"] += sum(f.guessed_text for f in opened)
    stats["told a merge would not hold"] += bool(left.doubts[0])
    stats["told others would read differently"] += bool(left.doubts[1])
    return [*lost(made, left), *left_behind(made, left), *next_time(made, left)]


def whole(seed: int, folder: Path, stats: Counter[str]) -> list[str]:
    """One run through the real import, lists, plan, confirmations and folders."""
    r = random.Random(seed)  # nosec B311
    made, out, drop = files(r), folder / "out", folder / "in"
    shutil.rmtree(out, ignore_errors=True)
    shutil.rmtree(drop, ignore_errors=True)
    drop.mkdir()
    for name, data in made.raw.items():
        (drop / name).write_bytes(data)
    args = ["--crm", "csv", "--files", str(drop), "--out", str(out), "--dates", "mdy"]
    if crm_import.main(args, say=lambda _: None) != 0:
        stats["not readable"] += 1
        return []
    if any(f.delimiter != made.delimiters[f.name] for f in read(drop, made.raw)):
        stats["taken for one column"] += 1  # nearly all of it is one column, so nothing shows what parts it
        return []
    with csv_desk.opened("acme", db=out / "warehouse.db", out=out) as d:
        d.make_lists()
        asked = d.proposals()
        if silent := _silent(d, asked):
            return silent
        said: dict[str, Any] = {}
        used: set[str] = set()
        for p in asked:
            if p.kind == "merge" and not {p.record_id, p.merge_record_id} & used and r.random() < 0.8:
                used |= {p.record_id, p.merge_record_id}
                said[p.id] = worklist.Answer(r.choice(("yes", "yes", "yes", "no")), swap=r.random() < 0.3)
            elif p.kind == "correct" and p.record_id not in used and r.random() < 0.2:
                said[p.id] = worklist.Answer("yes", p.change_to or r.choice(TYPED.get(p.field, ("Typed value",))))
        d.answer(said)
        try:
            plan = d.plan()
            asked_for = d.confirmation(plan.run_id)
        except WritebackError as err:
            stats[f"refused: {str(err)[:40]}"] += 1
            fine = ("no row says yes", "has nothing to change", "one name but for capitals")
            return [] if any(x in str(err) for x in fine) else [str(err)]
        where, shown = d.run_folder(plan.run_id), d.after(plan.run_id)
        trouble = r.choice(("none", "none", "none", "a later no", "the file is edited"))
        stats[f"between plan and yes: {trouble}"] += 1
        yes = next((i for i, a in said.items() if a.decision == "yes"), "")
        if trouble == "a later no":
            d.answer({yes: worklist.Answer("no")})
        elif trouble == "the file is edited":
            path = drop / r.choice(sorted(made.raw))
            path.write_bytes(path.read_bytes() + b"\n")
        try:
            d.apply(plan.run_id, name="Ana Ruiz", phrase=asked_for.phrase, digest=asked_for.digest, user="x")
        except WritebackError as err:
            return [str(err)] if trouble == "none" or (where / "clean").exists() else []
        if trouble != "none":
            return [f"approved although: {trouble}"]
    stats["merges"] += len(plan.pairs)
    stats["values corrected"] += len(plan.fixes)
    bad = [f"{n} was changed" for n, data in made.raw.items() if (drop / n).read_bytes() != data
           or (where / "before" / n).read_bytes() != data]  # fmt: skip
    if {p.name for p in (where / "clean").iterdir()} != set(made.raw):
        return [*bad, "a clean file is missing"]
    taken = {n: parse(made, n, took.read_bytes())[1:] if (took := where / "taken-out" / n).is_file() else [] for n in made.raw}
    differ = 0
    for n, table in made.tables.items():
        clean = parse(made, n, (where / "clean" / n).read_bytes())
        if (least := _least(table, clean, taken[n])) is None:
            bad.append(f"a row of {n} is missing")
        differ += least or 0
    stats["runs with every changed cell counted"] += not any(taken.values())
    if not any(taken.values()) and differ != sum(x["what"] == "cell" for x in shown):
        bad.append("the screen doesn't show every cell that changed")
    done = {x for p in plan.pairs for x in (p.keep, p.merge)}
    return bad + _next_month(made, out, folder / "in", where, asked, said, done, asked_for.warning, stats)


def _silent(d: csv_desk.CsvDesk, asked: Sequence[worklist.Proposal]) -> list[str]:
    """Rows that say the very same of a company with a website, twice in one file, and that nobody is asked about."""
    with (d.folder / csv_desk.ALIKE).open(encoding="utf-8-sig", newline="") as f:
        told = {x for r in csv.DictReader(f) for x in (r["one"], r["other"])}
    told |= {x for p in asked if p.kind == "merge" for x in (p.record_id, p.merge_record_id)}
    cleaner = csv_clean.Cleaner(d._files())
    twice: dict[tuple[str, ...], set[str]] = {}
    for r in cleaner.rows:
        if r.listed and r.account and cleaner.values[r.account].get("domain"):
            twice.setdefault((r.file.name, *r.cells), set()).add(r.account)
    return [f"nobody is asked about {sorted(x)}" for x in twice.values()
            if len(x) > 1 and any(f"csv:{key}" not in told for key in x)]  # fmt: skip


def _least(table: Table, clean: Table, gone: Table) -> int | None:
    """The fewest changed cells that make the file out of its clean copy and the rows taken out, both in order."""
    if len(table) != len(clean) + len(gone):
        return None
    best: dict[int, int] = {0: 0}  # rows taken out so far, and the fewest changed cells up to here
    for n, row in enumerate(table):
        now: dict[int, int] = {}
        for k, cost in best.items():
            if k < len(gone) and gone[k] == row:
                now[k + 1] = min(cost, now.get(k + 1, cost))
            if n - k < len(clean) and len(clean[n - k]) >= len(row):
                more = sum((row[i] if i < len(row) else "") != v for i, v in enumerate(clean[n - k]))
                now[k] = min(cost + more, now.get(k, cost + more))
        best = now
    return best.get(len(gone))


def _next_month(made: Made, out: Path, drop: Path, where: Path, asked: list[worklist.Proposal], said: dict[str, Any],
                done: set[str], warning: Sequence[str], stats: Counter[str]) -> list[str]:  # fmt: skip
    """The clean files are brought in: what was merged is not asked about again, and a no still stands."""
    for name in made.raw:
        (drop / name).write_bytes((where / "clean" / name).read_bytes())
    if crm_import.main(["--crm", "csv", "--files", str(drop), "--out", str(out), "--dates", "mdy"], say=lambda _: None):
        return ["the clean files can't be brought in"]
    with csv_desk.opened("acme", db=out / "warehouse.db", out=out) as d:
        d.make_lists()
        now = [p for p in d.proposals() if p.kind == "merge"]

    def sides(p: worklist.Proposal) -> tuple[tuple[str, str], ...]:
        d = p.details  # a person or deal with no id is known by its details, so a no lasts while they stay the same
        return tuple(sorted(((p.name, d["keep_domain"] or d["keep_about"]), (
            p.merge_name, d["merge_domain"] or d["merge_about"]))))  # fmt: skip

    def numbered(p: worklist.Proposal) -> int:
        return sum("-row-" not in i for i in (p.record_id, p.merge_record_id))

    pairs = [p for p in asked if p.kind == "merge"]
    before, after = Counter(map(sides, pairs)), Counter(map(sides, now))
    bad = []
    for p in pairs:
        answer = said.get(p.id)
        if answer and answer.decision == "no" and before[sides(p)] == 1 and after[sides(p)] == 1:
            stats["a no looked for the next month"] += 1
            # An id on rows of two companies can be the other one's next month, and then the pair is asked about again.
            if "" in {q.decision for q in now if sides(q) == sides(p) and numbered(q) == numbered(p)}:
                bad.append("a no was forgotten")
    told = any("would not all read as one" in w or "would be read differently" in w or "fit no company" in w for w in warning)
    merged = {(p.name or p.merge_name, p.details["keep_domain"] or p.details["merge_domain"]) for p in pairs
              if (a := said.get(p.id)) and a.decision == "yes" and {p.record_id, p.merge_record_id} <= done}
    merged |= {(p.merge_name, p.details["merge_domain"]) for p in pairs if p.record_id in done
               and p.merge_record_id in done and (a := said.get(p.id)) and a.decision == "yes" and a.swap}  # fmt: skip
    for name, site in {side for side in merged if all(side)}:
        if not told and any(sides(p) == ((name, site), (name, site)) for p in now):
            bad.append(f"asked again about {name!r}")
    return bad


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=2_000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--whole", action="store_true")
    args = ap.parse_args(argv)
    stats: Counter[str] = Counter()
    bad = 0
    with tempfile.TemporaryDirectory(dir=BOX) as tmp:
        for seed in range(args.seed, args.seed + args.runs):
            if wrong := (whole if args.whole else run)(seed, Path(tmp), stats):
                bad += 1
                if bad <= 20:
                    print(f"seed {seed}: {'; '.join(dict.fromkeys(wrong))}")
    print(f"{args.runs} runs, {bad} broke a promise; {dict(sorted(stats.items()))}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
