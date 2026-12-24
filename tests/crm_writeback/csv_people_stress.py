"""Stress for people and deals listed twice in CSV files: made-up files, random yeses, and what must hold whatever they
are.

    PYTHONPATH=src:. python -m tests.crm_writeback.csv_people_stress --runs 10000 [--seed 0]

A run writes random files full of near-repeats, corrects values and merges companies at random, then says yes to pairs
from the list and to foolish pairs that were never on it. `broken` checks the clean copies from the cells of the
original and the clean files alone, with none of the cleaner's own rules. Seeded: one seed is always the same run.
"""

from __future__ import annotations

import argparse
import csv
import io
import random
import re
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from gtm_stack.crm import csv_files
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.crm_writeback import csv_clean, csv_twins
from tests.crm_writeback.csv_stress import BOX

Table = list[list[str]]
At = tuple[str, int]
COMPANIES = [["Record ID", "Company Name", "Website"], ["1", "Acme", "acme.example"], ["2", "Acme Inc", "www.acme.example"],
             ["3", "Birch", "birch.example"], ["4", "Birch", ""], ["5", "Cedar", "cedar.example"]]  # fmt: skip
POOL = {
    "First Name": ("Ana", "Ana", "ana", "ANA ", "Bo", ""), "Last Name": ("Ruiz", "Ruiz", "RUIZ", "Oh", ""),
    "Email": ("ana@acme.example", "ana@acme.example", "Ana@Acme.example", "ana@birch.example", "bo@acme.example",
              "bo@gmail.com", "", "", "n/a", "ana@acme.example; bo@acme.example", "ana@acme.example (left)"),
    "Email Status": ("valid", "invalid", "", ""), "Email Opt In": ("yes", "no", "", ""),
    "Phone Number": ("212-555-0101", "+1 (212) 555-0101", "212-555-0101 x12", "212-555-0102", "", "", "555"),
    "Mobile": ("212-555-0101", "212-555-0103", "", ""), "Job Title": ("CEO", "Chief", "", "do not contact"),
    "Associated Company IDs": ("1", "2", "3", "4", "1;3", "9", "", ""),
    "Associated Company": ("Acme", "Acme Inc", "Birch", "acme", "Acme;Birch", "", ""),
    "Company Website": ("acme.example", "birch.example", "https://acme.example/x", "", ""),
    "Do Not Contact": ("yes", "no", "", "", "asked by phone"), "Notes": ("likes tea", "Do not call", "", "", "", "VIP"),
    "Street": ("1 Main St", "2 Oak St", "", ""), "City": ("Austin", "Boston", "", ""),
    "Order No": ("A-1", "A-2", "", ""), "Lead Status": ("New", "Open", "", ""), "Create Date": ("2026-01-02", "2026-02-03"),
    "Contact Owner": ("Kim", "Lee", ""), "LinkedIn": ("linkedin.com/in/ana", "linkedin.com/in/bo", "", ""),
    "Deal Name": ("Big order", "Big order", "big  order", "New site", ""),
    "Deal Stage": ("Closed Won", "Closed Won (Sales Pipeline)", "Open", "Open", "Closed Lost", ""),
    "Amount": ("900", "$900", "900", "120", ""), "Currency": ("USD", "EUR", "", ""),
    "Unsubscribed": ("yes", "yes", "", "2026-03-04"), "Product": ("Boots", "Gloves", "Boots", ""),
    "Close Date": ("2026-01-02", "2026-01-02", "2026-05-09", ""), "Contact Email": ("ana@acme.example", "bo@acme.example", ""),
}  # fmt: skip
PERSON = ("Email Status", "Email Opt In", "Phone Number", "Mobile", "Job Title", "Associated Company IDs",
          "Associated Company", "Company Website", "Do Not Contact", "Notes", "Street", "City", "Order No", "Lead Status",
          "Create Date", "Contact Owner", "LinkedIn", "Associated Deal IDs", "Reports To ID", "Contact Owner ID",
          "Old Number")  # fmt: skip
DEAL = ("Associated Company IDs", "Associated Company", "Amount", "Currency", "Close Date", "Notes", "Order No",
        "Associated Contact IDs", "Contact ID", "Contact Email", "Create Date", "Old Number", "Primary Contact ID")
POINTS = {"Associated Contact IDs": "people", "Contact ID": "people", "Reports To ID": "people", "Old Number": "people",
          "Primary Contact ID": "people", "Associated Deal IDs": "deals", "Deal ID": "deals"}  # a column of ids, and whose  # fmt: skip
# Two of these are two people or two orders: one row must not hold only one of them.
OWN = ("Notes", "Order No", "LinkedIn", "Old Number", "Reports To ID", "Contact ID", "Contact Email", "Primary Contact ID",
       "Contact Owner ID", "Product")  # fmt: skip
PAIRS = (("First Name", "Last Name"), ("Email", "Email Status"), ("Street", "City"), ("Amount", "Currency"))
EMPTY = ("", "n/a")
# Files whose rows are about a person or a deal of another file, by its id: who unsubscribed, and an order's lines.
SIDE = {"unsubscribed.csv": ("people", ["Contact ID", "First Name", "Last Name", "Email", "Unsubscribed"]),
        "lines.csv": ("deals", ["Deal ID", "Deal Name", "Product"])}  # fmt: skip
KIND = {"people.csv": "people", "more.csv": "people", "deals.csv": "deals", **{f: k for f, (k, _) in SIDE.items()}}


def _own(f: str) -> str:
    """The column with a row's own id."""
    return SIDE[f][1][0] if f in SIDE else "Record ID"


def _ids(v: str) -> list[str]:
    return re.split(r"[;,|\s]+", v)


@dataclass
class Made:
    tables: dict[str, Table]
    mode: dict[str, str]  # how each file's own ids are
    corrected: set[tuple[str, int, str]] = field(default_factory=set)  # file, row, header
    companies: dict[str, str] = field(default_factory=dict)  # company id merged away -> kept
    yes: list[tuple[str, At, At, str | None]] = field(default_factory=list)  # kind, stays, goes, why not
    listed: set[tuple[At, At]] = field(default_factory=set)
    joined: bool = False  # the list took two companies for one


def _table(r: random.Random, kind: str, ids: dict[str, list[str]], mode: str) -> Table:
    head = ["Record ID"] * (mode != "none")
    if kind == "people":
        head += [h for h in ("First Name", "Last Name", "Email") if r.random() < 0.9] or ["Email"]
        head += ["Email"] * ("Email" not in head and "Last Name" not in head)
        head += [h for h in PERSON if r.random() < 0.35]
    else:
        head += ["Deal Name", "Deal Stage"] + [h for h in DEAL if r.random() < 0.45]
    out = [head]

    def cell(h: str, n: int) -> str:
        if h == "Record ID":
            return ids[kind][n] if mode == "each" or r.random() < 0.7 else ""
        if h == "Contact Owner ID":
            return r.choice(("77001", "77002", ""))
        if h in POINTS:
            some = ids[POINTS[h]]
            return r.choice((";", ";", ", ", " | ", ",")).join(r.sample(some, r.randint(1, 2) if h.endswith("IDs") else 1)) if r.random() < 0.6 else (
                r.choice(("", "", "", "99999")))  # fmt: skip
        return r.choice(POOL[h])

    for n in range(r.randint(2, 5)):
        row = [cell(h, n) for h in head]
        if len(out) > 1 and r.random() < 0.7:  # a near-repeat of an earlier row
            old = r.choice(out[1:])
            row = [new if h == "Record ID" or r.random() < 0.15 else r.choice((was, was, was, "")) for h, was, new in zip(
                head, old, row, strict=False)]  # fmt: skip
        out.append(row)
    if r.random() < 0.05:
        out.append([*out[-1], "one cell too many"])
    return out


def files(r: random.Random) -> Made:
    long = r.random() < 0.8
    start = r.sample(range(91001, 91999), 12) if long else r.sample(range(1, 40), 12)
    ids = {"people": [str(x) for x in start[:6]], "deals": [str(x) for x in (start[:6] if r.random() < 0.2 else start[6:])]}
    made = Made({}, {})
    if r.random() < 0.8:
        made.tables["companies.csv"] = [list(x) for x in COMPANIES]
    for name, kind in (("people.csv", "people"), ("more.csv", "people"), ("deals.csv", "deals")):
        if name != "more.csv" or r.random() < 0.2:
            made.mode[name] = r.choice(("each", "each", "each", "some", "none"))
            made.tables[name] = _table(r, kind, ids, made.mode[name])
    for name, (kind, head) in SIDE.items():
        if r.random() < 0.3:
            main, columns = made.tables[f"{kind}.csv"], [h for h in head if h == head[0] or r.random() < 0.6]
            made.tables[name], strangers = [columns], r.random() < 0.15
            for _ in range(r.randint(1, 4)):
                about = dict(zip(main[0], r.choice(main[1:]), strict=False))
                made.tables[name].append([
                    about.get("Record ID", "") if h == head[0] and not strangers else r.choice(ids[kind])
                    if h == head[0] else about.get(h, "") if h in main[0] and r.random() < 0.9 else r.choice(POOL[h])
                    for h in columns])  # fmt: skip
    return made


def _write(t: Table) -> bytes:
    out = io.StringIO(newline="")
    csv.writer(out).writerows(t)
    return out.getvalue().encode()


def _read(folder: Path, tables: dict[str, Table]) -> list[csv_files.File]:
    out = []
    for name, t in tables.items():
        (folder / name).write_bytes(_write(t))
        out.append(csv_files.read(folder / name, fieldmap.Mapping_("csv", dict(fieldmap.DEFAULTS["csv"]))))
    return out


def answer(r: random.Random, made: Made, c: csv_clean.Cleaner) -> csv_twins.Twins:
    rows = csv_twins.Twins(c, {})
    one = {"2": "1"} if r.random() < 0.5 and {"1", "2"} <= set(c.values) else {}
    made.joined = bool(one)
    asked = [(kind, t.keep.id, t.merge.id, (t.keep.name, t.merge.name)) for kind, (same, _) in rows.found(
        one, lambda kind, t: False).items() for t in same]  # fmt: skip
    made.listed = {(at(c, a), at(c, b)) for _, a, b, _ in asked}
    if r.random() < 0.3:
        for obj, name, value in (("contacts", "job title", "Boss"), ("contacts", "email", "new@acme.example"),
                                 ("opportunities", "amount", "700")):  # fmt: skip
            for rid, (_, some) in r.sample(sorted(c.records(obj).items()), min(1, len(c.records(obj)))):
                was = c.current(obj, some, name)
                if was is not None and c.correct(obj, rid, name, was, value) is None:
                    x = some[0]
                    made.corrected |= {(x.file.name, x.number, x.file.header[i]) for i in range(len(x.file.header))}
    if one and r.random() < 0.8 and c.cannot("1", "2", [], ("Acme", "Acme Inc")) is None:
        c.merge("1", ["2"])
        made.companies["2"] = "1"
    foolish: list[tuple[str, str, str, tuple[str, str]]] = []
    for kind in csv_twins.KINDS:
        some = [x for x in c.rows if rows.kind(x) == kind]
        for _ in range(r.randint(0, 2) if len(some) > 1 else 0):
            one_row, other = r.sample(some, 2)
            as_was = [rows._one(csv_twins._as_it_was(x), {}).name for x in (one_row, other)]
            foolish.append((kind, one_row.here, other.here, (as_was[0], as_was[1])))
    todo = [x if r.random() < 0.75 else (x[0], x[2], x[1], (x[3][1], x[3][0])) for x in asked if r.random() < 0.9]
    gone: set[str] = set()
    kept: set[str] = set()
    for kind, a, b, names in (*todo, *foolish):  # as `cleanup.check_pairs` leaves them
        if {a, b} & gone or b in kept:
            continue
        why = rows.join(kind, a, b, names)
        made.yes.append((kind, at(c, a), at(c, b), why))
        if why is None:
            gone.add(b)
            kept.add(a)
    return rows


def at(c: csv_clean.Cleaner, here: str) -> At:
    return c.at[here].file.name, c.at[here].number


def _said(v: str) -> bool:
    return v.strip().lower() not in EMPTY


def _digits(v: str) -> str:
    return re.sub(r"\D", "", re.sub(r"x\d+$", "", v))[-10:]


def _no(h: str, v: str) -> bool:
    return (h == "Do Not Contact" and v not in ("no", "") and _said(v)) or v.lower() in ("do not call", "do not contact") or (
        h == "Email Opt In" and v == "no")  # fmt: skip


def broken(made: Made, c: csv_clean.Cleaner, clean: dict[str, Table], gone: dict[str, Table]) -> Iterator[str]:
    done = {b: a for _, a, b, why in made.yes if why is None}
    told = {(x.file, x.row, x.header, x.before) for x in c.list_of_changes()}
    said = {(x.file, x.row, x.column, x.before, x.after) for x in c.list_of_changes()}
    now: dict[At, list[str]] = {}
    for f, t in made.tables.items():
        out = [n for n in range(1, len(t) + 1) if (f, n) in c.out]
        if [t[n - 1] for n in out] != gone.get(f, [])[1:]:
            yield f"the rows taken out of {f} are not kept whole"
        stay = [n for n in range(1, len(t) + 1) if (f, n) not in c.out]
        if len(stay) != len(clean[f]):
            yield f"{f} has rows missing"
            return
        now |= {(f, n): row for n, row in zip(stay, clean[f], strict=True)}
        if f != "companies.csv" and set(out) != {n for g, n in done if g == f}:
            yield f"rows of {f} are out that nobody said yes to"

    def followed(h: str, y: str) -> bool:
        """A number under a header that doesn't say id is taken for one only when it is long: 20 may be a count."""
        return h in POINTS and (h != "Old Number" or len(y) >= csv_twins.LONG)

    def was(x: At) -> list[tuple[str, str]]:
        t = made.tables[x[0]]
        return list(zip(t[0], t[x[1] - 1], strict=False))

    def left(x: At) -> dict[str, str]:
        return dict(zip(made.tables[x[0]][0], now[x], strict=False))

    alive = {(f, x((f, n)).get(_own(f), "")) for f, n in now if f in KIND and n > 1
             for x in (lambda at: dict(was(at)), left)}  # fmt: skip
    ends: dict[tuple[str, str], str] = {}  # each id that is no more, and the one that took its place
    for b, a in done.items():
        old, new = dict(was(b)).get(_own(b[0]), ""), left(a).get(_own(b[0]), "")
        if old and (b[0], old) not in alive and (KIND[b[0]], old) not in ends:
            ends[KIND[b[0]], old] = new
        if old and not new:
            yield f"the id of row {b[1]} of {b[0]} is gone and the row that stays has none"
    ids = {(f, n): (KIND[f], dict(was((f, n))).get(_own(f), "")) for f, t in made.tables.items() if f in KIND
           for n in range(2, len(t) + 1)}  # fmt: skip
    joined = _together((ids[a], ids[b]) for b, a in done.items() if ids[a][1] and ids[b][1])
    after_id = {x: (i[0], left(x).get(_own(x[0]), "")) for x, i in ids.items() if x in now}
    for x, is_now in after_id.items():  # a row that stays, whose id gave way because of a yes in another file
        if ids[x] not in after_id.values() and is_now[1] in joined.get(ids[x], ()):
            ends.setdefault(ids[x], is_now[1])
    groups: dict[At, list[At]] = defaultdict(list)
    for b, a in done.items():
        groups[a].append(b)
        if a[0] != b[0]:
            yield "a row left its file because of another file"
        mine, own, theirs = left(a), dict(was(a)), dict(was(b))
        for h, v in theirs.items():
            has = mine.get(h, "")
            if not _said(v) or (*b, h) in made.corrected:
                continue
            if _no(h, v) and not _no(h, has):
                yield f"a no under {h} was lost"
            if v.lower().split() != has.lower().split() and (*b, h, v) not in told:
                yield f"{h} said something else and the list doesn't say so"
            if h in ("Email",) and not {x.lower() for x in re.findall(r"[\w.]+@[\w.]+", v)} <= {
                    x.lower() for x in re.findall(r"[\w.]+@[\w.]+", has)}:  # fmt: skip
                yield "an address was lost"
            if h in ("Phone Number", "Mobile") and (_digits(v) != _digits(has) or ("x" in v and "x" not in has)):
                yield "a phone number was lost"
            if h in OWN and h != _own(b[0]) and has != (
                    ends.get((POINTS[h], v), v) if followed(h, v) else v) and not _no(h, has):
                yield f"{h} was the row's own and was lost"
            if h.startswith("Associated") and "Company" not in h and not {
                    ends.get((POINTS[h], x), x) for x in _ids(v)} <= set(_ids(has)):  # fmt: skip
                yield f"one of {h} was lost"
            if h == "Associated Company IDs" and _said(own.get(h, "")) and not {
                    made.companies.get(x, x) for x in v.split(";")[1:]} <= set(has.split(";")):  # fmt: skip
                yield "a second company was lost"
        won = [x.get("Deal Stage", "").startswith("Closed Won") for x in (theirs, mine)]
        if won == [True, False]:
            yield "a won deal went into one that is not"
        if won[0] and theirs.get("Amount") and not mine.get("Amount"):
            yield "the money of a won deal is gone"
        key = "Associated Company IDs"
        if theirs.get(key) and own.get(key) and "companies.csv" in made.tables:
            goes, stays = (made.companies.get(v[key].split(";")[0], v[key].split(";")[0]) for v in (theirs, own))
            if goes != stays and goes in "12345" and stays in "12345":
                yield "two people or deals at different companies became one"
    changed_ids = {k: v for k, v in ends.items() if k[1]}
    for x, row in now.items():
        if x[1] == 1 or x[0] not in KIND or x[1] - 1 >= len(made.tables[x[0]]):
            continue
        before, after = was(x), left(x)
        for i, (h, v) in enumerate(before):
            new = row[i]
            if v != new and (x[0], x[1], i, v, new) not in said:
                yield f"{h} changed and the list doesn't say so"
            if (*x, h) in made.corrected or v == new:
                continue
            if h in POINTS or h == _own(x[0]):
                whose = POINTS.get(h, KIND[x[0]])
                want = [changed_ids.get((whose, y), y) if h not in POINTS or followed(h, y) else y for y in _ids(v)]
                if x not in groups and list(dict.fromkeys(want)) != _ids(new):
                    yield f"{h} points to the wrong record"
            elif "Company" in h:
                if not made.companies and x not in groups:
                    yield f"{h} changed though no company was merged"
            elif x not in groups:
                yield f"{h} changed on a row nobody asked about"
            elif _said(v) and not _no(h, new):
                yield f"{h} of the row that stays was written over"
        for h, v in after.items():
            whose = KIND[x[0]] if h == _own(x[0]) else POINTS.get(h, "")
            if any((h == _own(x[0]) or followed(h, y)) and changed_ids.get((whose, y), y) != y for y in _ids(v)):
                yield f"{h} still names a record that is gone"
        for one, two in PAIRS:  # one row's, never the first of one and the second of another
            if x in groups and after.get(one) and after.get(two) and not any((*y, one) in made.corrected for y in (x, *groups[x])):
                sources = [dict(was(y)) for y in (x, *groups[x])]
                if not any(all(s.get(h, "").strip().lower() in ("", after[h].strip().lower()) for h in (one, two))
                           and (s.get(one) or s.get(two)) for s in sources):  # fmt: skip
                    yield f"{one} and {two} come from two rows that don't agree"
    simple = not made.corrected and not made.joined
    # A row whose own id was followed is another record than the list asked about.
    seen = {(x.file, x.row) for x in c.list_of_changes() if x.kept and x.file in KIND and x.header == _own(x.file)}
    seen |= {x for x, i in ids.items() if any(i == ids[b] and x[0] != b[0] for b in done)}
    for _, a, b, why in made.yes:
        if why and simple and (a, b) in made.listed and not {a, b} & seen and not any(
                x in why for x in ("went into somebody else", "one names the other", "another row too",
                             "has rows about both")):  # as other yeses made it
            yield f"the list asked about a pair that can't be merged: {why}"
        seen |= {a, b} if why is None else set()


def _together(pairs: Iterable[tuple[tuple[str, str], tuple[str, str]]]) -> dict[tuple[str, str], set[str]]:
    """Every record id with all those the yeses make one with it, through any number of others."""
    out: dict[tuple[str, str], set[str]] = {}
    for a, b in pairs:
        some = out.get(a, {a[1]}) | out.get(b, {b[1]})
        out |= {(a[0], i): some for i in some}
    return out


def run(seed: int, folder: Path, stats: Counter[str]) -> list[str]:
    r = random.Random(seed)  # nosec B311
    made = files(r)
    opened = _read(folder, made.tables)
    c = csv_clean.Cleaner(opened)
    answer(r, made, c)
    tables = c.tables()
    clean, gone = ({f: csv_clean.table(csv_clean.write(t[k], ","), ",") for f, t in tables.items()} for k in (0, 1))
    bad = list(broken(made, c, clean, gone))
    again = _read(folder, clean)
    doubts = csv_clean.read_again(c, again, made.companies)
    told = {(x.file.name, x.number) for x, _ in doubts[2]}
    _, rows, _ = csv_files.link(again, Counter())
    shift = {f: [n for n in range(1, len(t) + 1) if (f, n) not in c.out] for f, t in made.tables.items()}
    ends: dict[str, set[str]] = defaultdict(set)
    holds: dict[str, set[str]] = defaultdict(set)
    for x in rows:
        old = c.at[f"{x.file.stem}-row-{shift[x.file.name][x.number - 1]}"]
        was = made.companies.get(c.was[old.here], c.was[old.here])
        twins_at = {c.was[y.here] for y, stay in c.out.values() if stay is old}
        if (old.file.name, old.number) not in told and not (was == "" and x.account in twins_at):
            ends[was].add(x.account)
            holds[x.account].add(was)
    # A company known by its first row's number has another once that row is out, so what counts is who is together.
    if not doubts[0] | doubts[1] and any(len(some) > 1 for some in (*ends.values(), *holds.values())):
        bad.append(f"rows read as at other companies than before, and nobody is told: {dict(ends)}")
    stats["pairs on the list"] += len(made.listed)
    stats["merged"] += sum(why is None for *_, why in made.yes)
    stats["refused"] += sum(why is not None for *_, why in made.yes)
    stats["merged, never on the list"] += sum(why is None and (a, b) not in made.listed and (b, a) not in made.listed
                                             for _, a, b, why in made.yes)  # fmt: skip
    stats["ids followed"] += sum("merged into" in x.why and x.header in POINTS and x.kept for x in c.list_of_changes())
    return bad


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=2_000)
    ap.add_argument("--seed", type=int, default=0)
    args = ap.parse_args(argv)
    stats: Counter[str] = Counter()
    bad = 0
    with tempfile.TemporaryDirectory(dir=BOX) as tmp:
        for seed in range(args.seed, args.seed + args.runs):
            if wrong := run(seed, Path(tmp), stats):
                bad += 1
                if bad <= 20:
                    print(f"seed {seed}: {'; '.join(dict.fromkeys(wrong))}")
    print(f"{args.runs} runs, {bad} broke a promise; {dict(sorted(stats.items()))}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
