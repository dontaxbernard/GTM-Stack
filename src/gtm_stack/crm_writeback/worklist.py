"""The two lists a person works through before a cleanup: `merges.csv` (records that look like one) and `fixes.csv`
(empty fields, and values that are messy or spelled several ways), each with an empty `decision` column. Only `yes`
changes anything. `change_to` holds a value the CRM's own records back up (`tidy.py`); a value we only think is right is
in `guess`, and is never written until a person types it into `change_to` or says yes to it on the page.

The lists come back from a spreadsheet, where one column can be sorted or slid without the others. So `worklist.json`
keeps what each row said when it was made, and a row whose ids no longer sit beside their own names is refused.
"""

from __future__ import annotations

import csv
import dataclasses
import io
import json
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from gtm_stack import crm_writeback as wb
from gtm_stack.crm_writeback import tidy, twins
from gtm_stack.crm_writeback.cleanup import RECORD, Pair
from gtm_stack.quality import review_lists

MERGES, FIXES, MADE, NOTES = "merges.csv", "fixes.csv", "worklist.json", "not_looked_at.txt"
FIX_HEADER = ("decision", "record", "record_id", "name", "field", "value_now", "change_to", "why", "guess")
# review_lists' company list, with the kind of record, and what tells two people or two deals apart.
MERGE_HEADER = ("decision", "suggestion", "record", "keep_record_id", "keep_name", "keep_domain", "keep_contacts",
                "keep_deals", "keep_about", "merge_record_id", "merge_name", "merge_domain", "merge_contacts",
                "merge_deals", "merge_about", "why")  # fmt: skip
MERGE_KEY = ("record", "keep_record_id", "keep_name", "merge_record_id", "merge_name")
FIX_KEY = ("record", "record_id", "name", "field")
OFFER = ("change_to", "why", "guess")  # what we proposed for a field, kept to tell it from what a person typed
NO_LIST = "there is no list to plan from: make one with --list"
YES, NO = frozenset({"yes", "y"}), frozenset({"no", "n", "", "not sure"})
BLANK = frozenset({"", "not sure"})
OBJECT = {label: obj for obj, label in RECORD.items()}
# Names and sites belong to one company, so another company's spelling says nothing about them.
OWN = ("name", "domain", "website", "url")


@dataclass(frozen=True)
class Proposal:
    """One row of either list, as a page shows it. `id` stays the same whichever record of a pair is kept."""

    id: str
    kind: str  # "merge" or "correct"
    record: str  # "company", "contact" or "deal"
    record_id: str  # the record that stays
    name: str
    why: str
    decision: str  # "yes", "no", "not sure", or "" for not answered; only a yes changes anything
    merge_record_id: str = ""  # the record merged away, for a merge
    merge_name: str = ""
    suggestion: str = ""  # "merge" when it looks safe, "check first" when it may be two companies
    # each side's domain, contacts and deals, or what a person or deal is known by
    details: Mapping[str, str] = dataclasses.field(default_factory=dict)
    field: str = ""  # for a correction
    value_now: str = ""
    change_to: str = ""
    guess: str = ""  # what we think it should say, for a person to confirm


@dataclass(frozen=True)
class Answer:
    decision: str  # "yes", "no", "not sure", or "" to take an answer back
    change_to: str | None = None  # the right value, for a correction; None keeps the one on the list
    swap: bool = False  # keep the other record of the pair


def _key(name: str, text: str) -> str:
    """What two spellings of one value share: letters and digits, without case, punctuation or spacing."""
    return tidy.country(text) if "country" in name.lower() else tidy.letters(text)


def spellings(name: str, values: Mapping[str, str], company: bool = False) -> dict[str, tuple[str, str]]:
    """By record id, a better value for a text field and why: the spelling most of the CRM uses, or the same value
    without stray spaces. With no clear majority nothing is proposed."""
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    if not any(w in name.lower() for w in OWN):
        for v in values.values():
            groups[_key(name, v)][tidy.squeeze(v)] += 1
    if company:  # one typed in capitals by many is no better than one written with care
        groups = {k: Counter({w: n for w, n in g.items() if not tidy.one_case(w)}) or g for k, g in groups.items()}
    out = {}
    for rid, v in values.items():
        best, why = tidy.squeeze(v), "stray spaces"
        ranked = groups.get(_key(name, v), Counter()).most_common(2)
        if ranked and ranked[0][0] != best and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
            best, why = ranked[0][0], f"{ranked[0][1]} other record(s) spell it this way"
        if best and best != v and best[0] not in wb.FORMULA_START:  # such a value is never written
            out[rid] = best, why
    return out


def fix_rows(obj: str, fields: Mapping[str, wb.Field], current: Mapping[str, Mapping[str, Any]],
             names: Mapping[str, str], crm: str,
             twin: Mapping[str, Sequence[tuple[str, Mapping[str, Any]]]] = MappingProxyType({}),
             near: Mapping[str, tidy.Near] = MappingProxyType({})) -> list[tuple[object, ...]]:  # fmt: skip
    """One row per empty field to fill in, and per messy value, under FIX_HEADER. `twin` holds, by record id, the
    records listed to merge into it and their values: an empty field one of them can fill says so. `near` is what the
    CRM says elsewhere about each record."""
    out: list[tuple[object, ...]] = []
    for name, f in fields.items():
        what = tidy.role(obj, name)
        text = {rid: str(v) for rid, row in current.items() if (v := row.get(name)) not in (None, "")}
        has = {rid: next(((i, row[name]) for i, row in twin.get(rid, ()) if row.get(name) not in (None, "")), None)
               for rid in current if rid not in text}  # fmt: skip
        better = {} if f.kind != "text" or what in ("title", "phone") else {
            rid: tidy.Idea(*x) for rid, x in spellings(name, text, what == "name").items()}  # fmt: skip
        if f.kind in ("text", "option") or what == "phone":
            ideas = tidy.ideas(obj, name, text, [rid for rid, found in has.items() if found is None], near)
            better |= {rid: x for rid, x in ideas.items() if f.kind != "option" or x.value in f.options}
        for rid in current:
            head = ("", RECORD[obj], f"{crm}:{rid}", names.get(rid, ""), name)
            now, x = text.get(rid, ""), better.get(rid)
            if x is not None:
                out.append((*head, now, *((x.value, x.why, "") if x.sure else ("", _asks(now, x), x.value))))
            elif found := has.get(rid):
                out.append((*head, "", "", f"empty, but {crm}:{found[0]} on {MERGES} has {found[1]}: a yes to that "
                            "merge can fill it, so type a value only if you don't merge them", ""))  # fmt: skip
            elif rid in has and what != "phone":  # most people have no second number, and nobody can guess one
                out.append((*head, "", "", "empty: type the right value in change_to", ""))
    return out


def _asks(now: str, x: tidy.Idea) -> str:
    return f"{'' if now else 'empty: '}we are not sure of the guess ({x.why}). If it is right, type it in change_to"


def companies(rows: Sequence[tuple[object, ...]]) -> list[tuple[object, ...]]:
    """`review_lists.merge_rows` under this list's own header."""
    old = [dict(zip(review_lists.MERGE_HEADER, r, strict=True)) for r in rows]
    return [tuple({**r, "record": "company"}.get(k, "") for k in MERGE_HEADER) for r in old]


def twin_rows(obj: str, found: Sequence[twins.Twin], crm: str) -> list[tuple[object, ...]]:
    """One row per pair of people or deals, the ones that look safe first."""

    def side(x: twins.One) -> tuple[object, ...]:
        return f"{crm}:{x.id}", x.name, "", "", "", x.about

    return [("", "merge" if t.safe else "check first", RECORD[obj], *side(t.keep), *side(t.merge), t.why)
            for t in sorted(found, key=lambda t: not t.safe)]  # fmt: skip


def said_no(folder: Path, before: Collection[tuple[str, frozenset[str]]]) -> set[tuple[str, frozenset[str]]]:
    """The pairs a person said no to, for a CRM, where a record keeps its id from one list to the next. The answers on
    the last list win over what earlier runs recorded (`before`), even when they were never planned."""
    try:
        last = {(OBJECT[p.record], frozenset((_bare(p.record_id), _bare(p.merge_record_id)))): p.decision
                for p in proposals(folder) if p.kind == "merge"}  # fmt: skip
    except wb.WritebackError:  # no list yet, or one too broken to read, which `save` still keeps
        last = {}
    return (set(before) - set(last)) | {pair for pair, said in last.items() if said == "no"}


def save(folder: Path, merge_rows: Sequence[tuple[object, ...]], fixes: Sequence[tuple[object, ...]],
         declined: Collection[tuple[str, frozenset[str]]] = (), left_out: Sequence[str] = ()) -> None:  # fmt: skip
    """Write both lists, with a no on the pairs that are `declined`, and in words what they leave out. An earlier list
    is moved to `earlier/`, never written over: it may hold someone's answers."""
    folder.mkdir(parents=True, exist_ok=True)
    if (folder / MADE).exists():
        old = folder / "earlier"
        old.mkdir(exist_ok=True)
        n = sum(1 for _ in old.iterdir()) + 1
        (old / str(n)).mkdir()
        for name in (MERGES, FIXES, NOTES, MADE):
            if (folder / name).exists():
                (folder / name).rename(old / str(n) / name)
    kind, keep, gone = (MERGE_HEADER.index(k) for k in ("record", "keep_record_id", "merge_record_id"))
    rows = [("no", *r[1:]) if (OBJECT[str(r[kind])], frozenset((_bare(r[keep]), _bare(r[gone])))) in declined else r
            for r in merge_rows]  # fmt: skip
    review_lists.save(folder / MERGES, MERGE_HEADER, rows)
    # What only needs a yes comes first, then the guesses, then what someone has to look up.
    ready, guess = FIX_HEADER.index("change_to"), FIX_HEADER.index("guess")
    fixes = sorted(fixes, key=lambda r: 0 if r[ready] else 1 if r[guess] else 2)
    review_lists.save(folder / FIXES, FIX_HEADER, fixes)
    made = {"merges": [_pick(r, MERGE_KEY) for r in _read(folder / MERGES, MERGE_HEADER)],
            "fixes": [_pick(r, FIX_KEY) for r in _read(folder / FIXES, FIX_HEADER)],
            "offers": [[_unquote(r[k]) for k in OFFER] for r in _read(folder / FIXES, FIX_HEADER)]}  # fmt: skip
    (folder / NOTES).write_text("".join(f"{x}\n" for x in left_out), encoding="utf-8")
    (folder / MADE).write_text(json.dumps(made) + "\n", encoding="utf-8")


def left_out(folder: Path) -> list[str]:
    """What the lists don't cover, in words."""
    if not (folder / NOTES).is_file():  # a list from before this was kept
        return []
    return (folder / NOTES).read_text(encoding="utf-8").splitlines()


def _merge_id(row: Mapping[str, str]) -> str:
    return f"merge {row['record']} " + " ".join(sorted((row["keep_record_id"], row["merge_record_id"])))


def _fix_id(row: Mapping[str, str]) -> str:
    return f"correct {row['record']} {row['record_id']} {row['field']}"


def _said(row: Mapping[str, str]) -> str:
    said = row["decision"].strip().lower()
    return "yes" if said in YES else "no" if said in NO - BLANK else said if said in BLANK else ""


def proposals(folder: Path) -> list[Proposal]:
    """Both lists as they stand, with the answers so far."""
    if not (folder / MADE).is_file():
        raise wb.WritebackError(NO_LIST)
    out = []
    for n, row in enumerate(_read(folder / MERGES, MERGE_HEADER), 2):
        r = {k: _unquote(v) for k, v in row.items()}
        _kind(MERGES, n, r)
        sides = {k: r[k] for k in MERGE_HEADER if k.endswith(("_domain", "_contacts", "_deals", "_about"))}
        out.append(Proposal(_merge_id(r), "merge", r["record"], r["keep_record_id"], r["keep_name"], r["why"], _said(r),
                            r["merge_record_id"], r["merge_name"], r["suggestion"], sides))  # fmt: skip
    for n, row in enumerate(_read(folder / FIXES, FIX_HEADER), 2):
        r = {k: _unquote(v) for k, v in row.items()}
        _kind(FIXES, n, r)
        out.append(Proposal(_fix_id(r), "correct", r["record"], r["record_id"], r["name"], r["why"], _said(r),
                            field=r["field"], value_now=r["value_now"], change_to=r["change_to"],
                            guess=r["guess"]))  # fmt: skip
    return out


def _kind(name: str, n: int, row: Mapping[str, str]) -> None:
    if row["record"] not in OBJECT:
        raise wb.WritebackError(f"{name} row {n}: its record column must say {', '.join(OBJECT)}, as it did when the "
                                "list was made")  # fmt: skip


def answer(folder: Path, answers: Mapping[str, Answer]) -> None:
    """Write answers into the lists by proposal id: all of them, or none when one can't be taken."""
    known = {p.id for p in proposals(folder)}
    if not set(answers) <= known:
        raise wb.WritebackError("an answer is for a row that is not on the list any more: open the list again")
    if not all(a.decision in ("yes", "no", "not sure", "") for a in answers.values()):
        raise wb.WritebackError("the decision must be yes, no, not sure or empty")
    merges, fixes = _read(folder / MERGES, MERGE_HEADER), _read(folder / FIXES, FIX_HEADER)
    for r in merges:
        if (a := answers.get(_merge_id(r))) is not None:
            r["decision"] = a.decision
            if a.swap:
                for k in [k for k in r if k.startswith("keep_")]:
                    other = "merge_" + k.removeprefix("keep_")
                    r[k], r[other] = r[other], r[k]
    for r in fixes:
        if (a := answers.get(_fix_id(r))) is not None:
            r["decision"] = a.decision
            r["change_to"] = r["change_to"] if a.change_to is None else a.change_to.strip()
            if a.decision == "yes" and not r["change_to"]:
                raise wb.WritebackError("a correction needs the right value before it can be a yes")
    for name, header, rows in ((MERGES, MERGE_HEADER, merges), (FIXES, FIX_HEADER, fixes)):
        new = folder / f"{name}.new"  # so a crash leaves the old answers whole, never half a list
        review_lists.save(new, header, [_pick(r, header) for r in rows])
        new.replace(folder / name)


def _bare(record_id: object) -> str:
    return str(record_id).split(":", 1)[-1]


def _pick(row: Mapping[str, str], key: Sequence[str]) -> list[str]:
    return [row[k] for k in key]


def _read(path: Path, header: Sequence[str]) -> list[dict[str, str]]:
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            text = f.read()
        # A spreadsheet writes `;` between columns where the comma is the decimal mark.
        comma = ";" if text.partition("\n")[0].count(";") in (len(header) - 1, len(header) - 2) else ","
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=comma, strict=True))
    except (OSError, UnicodeDecodeError, csv.Error):
        raise wb.WritebackError(f"{path} can't be read: save it as CSV UTF-8, or make the list again") from None
    if rows and tuple(header) == FIX_HEADER and tuple(rows[0]) == FIX_HEADER[:-1]:  # from before there were guesses
        rows = [[*r, "guess" if n == 0 else ""] if r else r for n, r in enumerate(rows)]
    if not rows or tuple(rows[0]) != tuple(header):
        raise wb.WritebackError(f"{path.name}: the column headings are not the ones the list was made with")
    if bad := [n for n, r in enumerate(rows[1:], 2) if r and len(r) != len(header)]:
        raise wb.WritebackError(f"{path.name} row {bad[0]}: it has too many or too few columns")
    return [dict(zip(header, r, strict=True)) for r in rows[1:] if any(r)]


def _decision(path: str, n: int, row: Mapping[str, str]) -> bool | None:
    """True for a yes, False for a typed no, None for an empty cell or "not sure" (no change, and asked again)."""
    said = row["decision"].strip().lower()
    if said not in YES | NO:
        raise wb.WritebackError(f"{path} row {n}: the decision must be yes, no or empty")
    return True if said in YES else None if said in BLANK else False


def _made(folder: Path) -> tuple[list[tuple[str, ...]], dict[tuple[str, ...], list[str]]]:
    """The pairs as they were listed, and what was proposed for each field."""
    try:
        made = json.loads((folder / MADE).read_text(encoding="utf-8"))
        known, listed = [tuple(r) for r in made["merges"]], [tuple(r) for r in made["fixes"]]
        return known, dict(zip(listed, made.get("offers") or [["", "", ""]] * len(listed), strict=True))
    except (OSError, ValueError, KeyError, TypeError):
        raise wb.WritebackError(NO_LIST) from None


def answered(folder: Path) -> list[tuple[object, ...]]:
    """The corrections with an answer, as `save` takes them: with what we proposed and not what a person typed, or the
    manager would be told that our lists back up a typed value."""
    offers = _made(folder)[1]
    out: list[tuple[object, ...]] = []
    for row in _read(folder / FIXES, FIX_HEADER):
        if _said(row) and (offer := offers.get(tuple(_pick(row, FIX_KEY)))) is not None:
            r = {k: _unquote(v) for k, v in row.items()} | dict(zip(OFFER, offer, strict=True))
            out.append(tuple(r[k] for k in FIX_HEADER))
    return out


def read(folder: Path, crm: str) -> tuple[list[Pair], list[Pair], list[wb.Change]]:
    """The merges a person said yes to, the ones they typed no to, and the corrections they said yes to."""
    known, offers = _made(folder)
    # The other record may be the better one to keep: a person can swap the two sides of a row.
    pairs_known = {*known, *((what, c, d, a, b) for what, a, b, c, d in known)}
    yes: list[Pair] = []
    no: list[Pair] = []
    for n, row in enumerate(_read(folder / MERGES, MERGE_HEADER), 2):
        said, key = _decision(MERGES, n, row), tuple(_pick(row, MERGE_KEY))
        if said is None:
            continue
        if key not in pairs_known:
            raise wb.WritebackError(f"{MERGES} row {n}: the ids and names don't match a pair on the list, as when one "
                                    "column was sorted without the others")  # fmt: skip
        # The leading quote is the list's own, for a name a spreadsheet would run as a formula.
        pair = Pair(_bare(key[1]), _bare(key[3]), _unquote(key[2]), _unquote(key[4]), row["suggestion"], row["why"],
                    OBJECT[row["record"]])  # fmt: skip
        (yes if said else no).append(pair)
    changes = []
    for n, row in enumerate(_read(folder / FIXES, FIX_HEADER), 2):
        if not _decision(FIXES, n, row):
            continue
        if (which := tuple(_pick(row, FIX_KEY))) not in offers:
            raise wb.WritebackError(f"{FIXES} row {n}: the record, name and field don't match a row on the list, as "
                                    "when one column was sorted without the others")  # fmt: skip
        if not (value := _unquote(row["change_to"].strip())):
            raise wb.WritebackError(f"{FIXES} row {n}: it says yes, but change_to is empty")
        changes.append(wb.Change(OBJECT[row["record"]], row["record_id"], row["field"], value,
                                 _unquote(row["value_now"]), _unquote(row["name"]),
                                 *_backed(value, *offers[which])))  # fmt: skip
    said_once = {(p.object, frozenset((p.keep, p.merge))) for p in (*yes, *no)}
    if len(said_once) != len(yes) + len(no):
        raise wb.WritebackError(f"{MERGES}: one pair is on two rows")
    return yes, no, changes


def _backed(value: str, offered: str, why: str, guess: str) -> tuple[str, bool]:
    """Where a value with a yes comes from, for the manager, and whether the CRM's own records back it up."""
    if value == offered:
        return why, True
    return ("a guess from your records, confirmed by whoever answered the list" if value == guess else
            "typed by whoever answered the list"), False  # fmt: skip


def _unquote(cell: str) -> str:
    return cell[1:] if cell[:1] == "'" and cell[1:].lstrip()[:1] in ("=", "+", "-", "@") else cell
