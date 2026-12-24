"""What went wrong in a CRM since the last check: new duplicates, details that went missing, and values that are
probably wrong. It compares today's findings (`dedupe`, `plausible`, empty fields) with a small file kept from the last
check, and gives each problem the day it was first seen. It only finds and reports: nothing here changes a CRM.

Duplicates are kept as groups, not pairs. Which record of a pair is "the duplicate" flips when a contact or deal moves,
and that is not a new problem. A group of n records holds n - 1 duplicates; a new one is a record, or a whole group,
that joins another.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack.quality import dedupe, plausible
from gtm_stack.quality.review_lists import LABELS, WHY

Rows = Sequence[Mapping[str, Any]]
State = dict[str, Any]
Finding = tuple[str, str, str]  # record ("company", "contact" or "deal"), its key, the problem
VERSION = 1
START = ""  # the first-seen day of what the first check already found: open, and never new
STAMP = "%Y-%m-%dT%H:%M:%SZ"
HISTORY_DAYS = 400  # days of totals kept: over a year, so a month can be set beside the same one last year
# Past both, a change is more likely in what the tool can read (a token, a mapping, another file) than in the CRM.
SUDDEN, SUDDEN_SHARE = 5, 0.1
ROW_ID = re.compile(r"csv:.+-row-\d+", re.DOTALL)  # `crm.csv_files` names a record with no id by its file and row
HELD = "csv:="  # starts the key of such a record: what it holds
OTHER_RECORD = re.compile(r" as (?:contact|deal) .+", re.DOTALL)  # the id `plausible` ends a repeat with


class Refused(RuntimeError):
    """The check stopped, because what it would report could be wrong."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind  # for run health: a code, never the message


@dataclass(frozen=True)
class Scan:
    """Everything wrong today. Records go by key (`keys`), and `ids` gives each key's record id."""

    ids: Mapping[str, Mapping[str, str]]  # record -> key -> id
    groups: tuple[frozenset[str], ...]  # companies that look like one
    fixes: Mapping[Finding, str]  # and the id of the record each is on


def _natural(text: str) -> tuple[int, str]:
    """Orders ids as numbers, so a CRM's newer record comes after its older one ("c:9" before "c:10")."""
    return len(text), text


def keys(rows: Rows, id_column: str, says: Sequence[str]) -> dict[str, str]:
    """Record id -> a key that is the same at the next check. It is the CRM's own id. A CSV row without one is named by
    its file and row, which move when the file is sorted, so it goes by what the columns in `says` hold, and rows that
    hold the same are numbered."""
    out, seen = {}, Counter[str]()
    for r in sorted(rows, key=lambda r: _natural(str(r[id_column]))):
        key = str(r[id_column])
        if ROW_ID.fullmatch(key):
            held = hashlib.sha256("\0".join(str(r.get(c) or "").strip().lower() for c in says).encode()).hexdigest()
            seen[held] += 1
            key = f"{HELD}{held[:16]}#{seen[held]}"
        out[str(r[id_column])] = key
    return out


def _on(record: str, key: Mapping[str, str], wrong: Mapping[str, Iterable[str]]) -> dict[Finding, str]:
    """The findings by record id, by key instead. Rows that hold the same can't be told apart from one file to the
    next, so theirs are numbered per problem: two of three have no owner, whichever two."""
    out: dict[Finding, str] = {}
    seen = Counter[tuple[str, str]]()
    for i in sorted(wrong, key=_natural):
        for problem in wrong[i]:
            k = key[i]
            if k.startswith(HELD):
                same = k.split("#")[0]
                seen[same, problem] += 1
                k = f"{same}#{seen[same, problem]}"
            out[record, k, problem] = i
    return out


def contact_keys(contacts: Rows) -> dict[str, str]:
    return keys(contacts, "contact_id", ("email_hash",))


def duplicates(accounts: Rows) -> dedupe.Result:
    """`dedupe` compares names across websites for one record of each website only. The merge list picks that record by
    its contacts and deals, so moving a contact can add or drop a match. Here it is the oldest record, which stays."""
    company = keys(accounts, "account_id", ("domain", "name"))
    oldest = sorted(company, key=lambda i: _natural(company[i]), reverse=True)
    return dedupe.find_duplicates(accounts, {i: (n, 0) for n, i in enumerate(oldest)})


def scan(accounts: Rows, contacts: Rows, deals: Rows, found: dedupe.Result, now: datetime) -> Scan:
    company = keys(accounts, "account_id", ("domain", "name"))
    person = contact_keys(contacts)
    deal = keys([d | {"account_id": company.get(str(d["account_id"]), "")} for d in map(dict, deals)], "opp_id",
                ("account_id", "amount", "created_at"))  # fmt: skip
    groups: dict[str, set[str]] = {}
    for m in found.matches:
        b, a = sorted((groups.setdefault(company[k], {company[k]}) for k in (m.duplicate_id, m.survivor_id)), key=len)
        a |= b
        groups |= dict.fromkeys(b, a)
    empty = {str(a["account_id"]): [f"missing {label}" for f, label in LABELS.items() if a.get(f) in (None, "")]
             + plausible.account(a) for a in accounts if not a.get("merged_into")}  # fmt: skip
    # Oldest first, so of two records that repeat each other the newer one is named.
    people = sorted(contacts, key=lambda r: _natural(str(r["contact_id"])))
    money = sorted(deals, key=lambda r: _natural(str(r["opp_id"])))
    fixes = _on("company", company, empty)
    for record, key, wrong in (("contact", person, plausible.contacts(people, accounts, {})),
                               ("deal", deal, plausible.deals(money, accounts, now))):  # fmt: skip
        fixes |= _on(record, key, {i: [OTHER_RECORD.sub(f" as another {record}", w) for w in why]
                                   for i, why in wrong.items()})  # fmt: skip
    ids = {r: {key: i for i, key in k.items()} for r, k in (("company", company), ("contact", person), ("deal", deal))}
    return Scan(ids, tuple(frozenset(g) for g in {id(g): g for g in groups.values()}.values()), fixes)


def rules(mapping_id: str) -> str:
    """Changes when a check or the field mapping does, so what it finds then isn't blamed on the CRM."""
    source = b"".join(Path(m).read_bytes() for m in (dedupe.__file__, plausible.__file__, __file__))
    return hashlib.sha256(source + mapping_id.encode()).hexdigest()


def _sudden(what: str, n: int, of: int, hint: str) -> None:
    if n > SUDDEN and n > SUDDEN_SHARE * of:
        raise Refused("sudden_change", f"{n} of {of} companies {what} since the last check. {hint}")


def check_sudden(last: State, today: Scan) -> None:
    """Refuse a change too big to be ordinary mess, before it is reported or remembered as one."""
    known, here = set(last["accounts"]), today.ids["company"]
    _sudden("are not in the CRM copy any more", len(known - set(here)), len(known), "Another file or account?")
    before = {(f[1], f[2]) for f in last["open"] if f[0] == "company"}
    now = {(k, p) for r, k, p in today.fixes if r == "company" and k in known}
    for label in LABELS.values():
        p = f"missing {label}"
        had = {k for k in known & set(here) if (k, p) not in before}
        _sudden(f"lost their {label}", sum((k, p) in now for k in had), len(had),
                "Check the field mapping and what the token can read.")  # fmt: skip
    part = _parts(last["groups"])
    joined = sum(len({part.get(k, k) for k in g & known}) - 1 for g in today.groups if g & known)
    _sudden("became duplicates", joined, len(known), "Check the field mapping.")


def _parts(groups: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Each grouped record -> one name for its group."""
    return {k: name for g in groups for name in [min(g)] for k in g}


def compare(last: State | None, today: Scan, *, now: datetime, data_at: str, rules_id: str) -> State:
    """The file to keep: every open problem with the day it was first seen, and the day's totals of new and closed.
    Open before + new - fixed - gone = open now."""
    at = now.strftime(STAMP)
    old: State = last or {"accounts": [], "groups": [], "open": [], "history": {}}
    first = START if last is None else at
    # A date in the future (the clock was wrong) would stay new for as long; it was seen by now at the latest.
    seen = {(r, k, p): (min(d, at), blanked) for r, k, p, d, blanked in old["open"]}
    known = set(old["accounts"])

    def entry(f: Finding) -> list[Any]:
        """The finding, its day, and whether the field was filled in at the last check."""
        return [*f, *seen.get(f, (first, f[0] == "company" and f[1] in known and f[2].startswith("missing ")))]

    tally: Counter[str] = Counter()
    tally["new"] = len(today.fixes.keys() - seen.keys())
    for record, key, _ in seen.keys() - today.fixes.keys():
        tally["fixed" if key in today.ids[record] else "gone"] += 1
    groups, joined = _regroup(old, today, first, at)
    tally["new"] += joined
    here = today.ids["company"]
    where = _parts(groups)
    for g in old["groups"]:
        left = [k for k in g if k in here]
        parts = len({where.get(k, k) for k in left})
        tally["gone"] += len(g) - max(len(left), 1)
        tally["fixed"] += max(parts - 1, 0)
    history = {d: dict(t) for d, t in old["history"].items()}
    if last is not None:
        day = Counter(history.get(at[:10], {}))
        day.update(tally)
        history[at[:10]] = {k: day[k] for k in ("new", "fixed", "gone")}
    kept = sorted(history)[-HISTORY_DAYS:]
    return {"version": VERSION, "checked_at": at, "data_at": data_at, "rules": rules_id, "accounts": sorted(here),
            "groups": groups, "open": sorted(map(entry, today.fixes)),
            "history": {d: history[d] for d in kept}}  # fmt: skip


def _regroup(old: State, today: Scan, first: str, at: str) -> tuple[list[dict[str, str | None]], int]:
    """Today's groups with the day each record joined (None for the one the others joined), and how many joined now."""
    was = {k: (n, d) for n, g in enumerate(old["groups"]) for k, d in g.items()}
    known = set(old["accounts"])
    out, joined = [], 0
    for members in sorted(map(sorted, today.groups)):
        parts: dict[object, dict[str, str | None]] = defaultdict(dict)
        for k in members:
            n, d = was.get(k, (k, None))
            parts[n][k] = min(d, at) if d else d
        for p in parts.values():  # the one the others joined has left: the longest there takes its place
            if None not in p.values():
                p[min(p, key=lambda k: (p[k], _natural(k)))] = None
        # The biggest group is the one joined; between two single records, the one that was there before.
        main, *rest = sorted(parts.values(),
                             key=lambda p: (-len(p), not known & set(p), _natural(min(p, key=_natural))))  # fmt: skip
        for p in rest:
            main |= {k: first if d is None else d for k, d in p.items()}
        joined += len(rest)
        out.append(main)
    return out, joined


def count(state: State) -> int:
    """How many problems are open."""
    return len(state["open"]) + sum(len(g) - 1 for g in state["groups"])


def since(now: datetime, days: int) -> str:
    """The first day of the last `days` days."""
    return (now - timedelta(days=days)).strftime("%Y-%m-%d")


def fresh(state: State, start: str) -> tuple[list[tuple[str, str]], list[list[Any]]]:
    """The duplicates (key, day) and other findings first seen at `start` or later."""
    return ([(k, d) for g in state["groups"] for k, d in g.items() if d and d >= start],
            [f for f in state["open"] if f[3] >= start])  # fmt: skip


def closed(state: State, start: str) -> Counter[str]:
    """How many problems went away from `start` on: `fixed`, or `gone` with their record."""
    total: Counter[str] = Counter(fixed=0, gone=0)
    for day, t in state["history"].items():
        if day >= start:
            total.update({k: t.get(k, 0) for k in total})
    return total


HEADER = ("found_on", "record", "record_id", "name", "contacts", "deals", "problem")


def rows(state: State, today: Scan, start: str, *, accounts: Rows, found: dedupe.Result,
         people: Mapping[str, int], money: Mapping[str, int]) -> list[tuple[object, ...]]:  # fmt: skip
    """One line per record and day, newest first, then the companies with the most deals."""
    by_id = {str(a["account_id"]): a for a in accounts}
    # A match each record is in: where it is the duplicate, else where it is the one to keep.
    twin = {m.survivor_id: (m.duplicate_id, m.kind) for m in reversed(found.matches)}
    twin |= {m.duplicate_id: (m.survivor_id, m.kind) for m in found.matches}
    dupes, fixes = fresh(state, start)
    said: dict[tuple[str, str, str], list[str]] = defaultdict(list)
    for key, day in dupes:
        i = today.ids["company"][key]
        other, kind = twin[i]
        said[day[:10], "company", i].append(f"may be the same company as {other} {by_id[other]['name']} ({WHY[kind]})")
    for record, key, problem, day, blanked in fixes:
        i = today.fixes[record, key, problem]
        said[day[:10], record, i].append(problem + " (it was filled in before)" * blanked)
    out = [(day, record, i, by_id[i]["name"] if record == "company" else "", people.get(i, 0) if record == "company"
            else "", money.get(i, 0) if record == "company" else "", "; ".join(why))
           for (day, record, i), why in said.items()]  # fmt: skip
    out.sort(key=lambda r: _natural(r[2]))
    out.sort(key=lambda r: (r[0], r[5] or 0, r[4] or 0), reverse=True)
    return list(out)

