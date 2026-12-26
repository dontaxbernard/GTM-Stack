"""Clean a business's CRM: the field corrections and the merges (of companies, contacts, deals and Salesforce leads) a
person said yes to, with the records saved before and after. Design: docs/designs/16-crm-cleanup.md.

    plan    read every affected record, save `before.json`, `before.csv` and `after.csv`, and store the plan.
            Nothing is sent.
    apply   check the saved files, then write the corrections (`crm_writeback.apply`), then merge one pair at a time:
            read both records again, merge, read the result back and compare it with what both held. A merge that lost
            something stops the run, and so do three in a row that the CRM refused. It can do a few as a trial. Asked
            again, it goes on where it stopped. It waits by itself while the CRM is away or out of calls (`pace`).
    check   read the merges a run left unsettled, and save what the CRM holds now. Sends nothing.

A merge can't be undone, so it is off until the business sets `max_merges`, is never sent twice, and is skipped when
either record changed after `before.json` was saved. Nothing here deletes a record or empties a field.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import zip_longest
from pathlib import Path
from typing import IO, Any, Protocol

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Client
from gtm_stack.crm import csv_files, csv_send
from gtm_stack.crm_writeback import twins
from gtm_stack.crm_writeback.pace import GIVE_UP, Pace, full
from gtm_stack.data.lifecycle import sha256_file
from gtm_stack.quality import review_lists

# The order merges are made in: once two companies are one, their people and deals are at one company.
RECORD = {"accounts": "company", "contacts": "contact", "leads": "lead", "opportunities": "deal"}
PLURAL = {"accounts": "companies", "contacts": "contacts", "leads": "leads", "opportunities": "deals"}
BEFORE, BEFORE_CSV, AFTER_CSV = "before.json", "before.csv", "after.csv"
LAST_LOOK = "before-merge.jsonl"  # both records of each pair again, read just before its merge
MERGED = "merged.jsonl"  # each merged record as it was read back, for the merges into it that are still to come
RESULT_CSV, LIVE_CSV = "result.csv", "after-live.csv"
SAVED_HEADER = ("record", "record_id", "name", "what", "field", "value")
AFTER_HEADER = ("record", "record_id", "name", "what", "field", "value_after", "value_replaced", "from_record_id")
RESULT_HEADER = ("change", "record", "record_id", "name", "field", "before", "after", "merged_record_id",
                 "result_record_id", "outcome", "detail")  # fmt: skip
OLD_PART = ("records", "editable", "links_read", "links_not_read", "rules", "decides")
# shortcut: the waits, in seconds, for a CRM to show a merged record whole; set them from the first live test CRM.
WAITS = (2.0, 5.0, 10.0, 20.0, 40.0, 60.0)  # HubSpot took over 17 seconds to show one of 12 live merges
NOT_READ = "not read back yet"
IN_A_ROW = 3  # merges the CRM refused, one after the other, before the run stops: then it is not about one record
GO_ON_DAYS = 7  # after its plan: a cleanup waits for a manager, and reads each record again just before its merge
AT_A_TIME = 50  # records read between two looks at how many calls the CRM has left
# Two companies linked to each other as parent and child are two companies on purpose, and so are two linked people.
FAMILY = "companies"
SKIPPED = "skipped by "  # how the detail of a merge starts that the manager said no to
OF_KIND = {name: obj for obj, name in PLURAL.items() if obj != "leads"}  # HubSpot's leads are records of another kind
# A field that names the company a person is at. HubSpot sets it again when that company is merged.
COMPANY_FIELD = "associatedcompanyid"
# A link's label ("Primary", "Parent Company") is saved as a kind of its own: "contacts labelled Primary".
LABELLED = " labelled "
# Ways a value asks to be left alone, beside `csv_send.SAYS_SO`: with letters and spaces only.
LEAVE = re.compile(r"\b(do no?t|don ?t|never|stop( all)?|no( more| further)) ?(please )?(ever )?(e ?mail|call|"
                   r"contact|phone|ring|text|solicit|sms|disturb|market)(?!ed)|\bno (calls|calling|contacting|texts)|"
                   r"\bdn[ce]\b|\bopt(ed|ing)? ?out|\bunsubscribe|\bremove (from|me|us|them)\b|\btake (me|us|them) off|"
                   r"\b(ask(ed|s)?|want(ed|s)?|wish(ed|es)?|request(ed|s)?|told)( (me|us))?( (to|not|be))* "
                   r"(stop|removed?|removal|left alone|no contact|erased?|erasure|deleted?|deletion|forgotten)|"
                   r"\bno longer wants?\b|\bleave (me|us|them|him|her) alone|\bgdpr\b|\bdo not pursue|\bdeceased\b")
# A field where anything but a no means the same, by its name in small letters and digits.
NO_FIELD = re.compile(csv_send.OPT_OUT.pattern + r"|unsubscrib|"
                      r"(dont|donot|no|not|never)(call|contact|e?mail|phone|text|sms|solicit)"
                      r"|^dnc|dnc$")  # fmt: skip
NowId = Callable[[str, str], str]  # (kind of record, id) -> the id that record has now
Ours = dict[tuple[str, str], dict[str, tuple[str | None, wb.Field]]]  # (kind, id) -> field -> what we wrote there
# Logged by the hour on a busy account. A new one is no reason to skip a pair: a merge moves it like the others.
ACTIVITY = frozenset({"notes", "calls", "emails", "meetings", "tasks", "communications", "postal_mail",
                      "Tasks", "Events", "Emails", "Notes", "Attachments", "ContentDocumentLinks"})  # fmt: skip


@dataclass(frozen=True)
class Snapshot:
    """One record as the CRM holds it: every field with a value, and the ids of what is linked to it, by kind."""

    values: Mapping[str, str]
    links: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class Pair:
    """Two records of one kind a person decided on, by the CRM's own ids, with the names they were shown."""

    keep: str
    merge: str
    keep_name: str = ""
    merge_name: str = ""
    suggestion: str = ""  # what the list said of the pair: "merge" or "check first", and why
    why: str = ""
    object: str = "accounts"
    via: str = ""  # the record the person said yes to, when that one goes into `keep` too: then this one goes with it
    via_name: str = ""

    @property
    def asked(self) -> Pair:
        """The pair as the person was asked about it."""
        return Pair(self.via, self.merge, self.via_name, self.merge_name, self.suggestion, self.why,
                    self.object) if self.via else self  # fmt: skip


class Merger(Protocol):
    """The calls a CRM needs before its records can be merged, for each kind in the adapter's `merges`. `decides` are
    the fields where the CRM doesn't simply keep the kept record's value, with its rule in words; `merge_seconds` is how
    long one merge may take, and `usual_seconds` how long one takes with the reading around it; `also_lost` tells the
    approver what else a merge ends, in this CRM; `behind` is each kind of link the CRM keeps for itself, which the last
    question counts and the before file names."""

    crm: str
    decides: Mapping[str, Mapping[str, str]]
    merge_seconds: float
    usual_seconds: float
    also_lost: Mapping[str, tuple[str, ...]]
    behind: re.Pattern[str]

    def fields(self, client: Client, obj: str) -> dict[str, bool]:
        """Every field of a kind by name, and whether a person can edit it (the CRM changes the others itself)."""
        ...

    def rules(self, client: Client, obj: str) -> dict[str, list[Any]]:
        """`together`: sets of fields that only make sense side by side, such as an address. `numbered`: fields where
        each record has a value of its own that nobody can carry over. `said_no`: yes or no fields where a yes means
        "leave me alone", so a yes on either record has to stay a yes."""
        ...

    def kinds(self, client: Client, obj: str, rid: str) -> tuple[list[str], list[str]]:
        """The kinds of link to read beside the usual ones, and those we can't read, or know not to move."""
        ...

    def snapshot(self, client: Client, obj: str, rids: Sequence[str], names: Sequence[str],
                 more: Sequence[str] = ()) -> dict[str, Snapshot]:  # fmt: skip
        """Each record that exists, with every field and link, `more` being kinds of link beside the usual ones."""
        ...

    def refuses(self, client: Client, obj: str) -> Callable[[Snapshot, Snapshot], str | None]:
        """This CRM's own reasons not to merge a second record into a first one, or None."""
        ...

    def merge(self, client: Client, obj: str, keep: str, merge: str, fill: Mapping[str, str]) -> str:
        """Merge one pair and return the id of the record the CRM kept. `fill` are the values only the other record
        has, and any "leave me alone", for a CRM that carries neither over by itself. Raises `Unknown`
        when it may have landed."""
        ...

    def now_at(self, client: Client, obj: str, rid: str) -> str | None:
        """The id the CRM answers with for `rid`: itself, the record it was merged into, or None if it has neither."""
        ...

    def look(self, client: Client) -> None:
        """A cheap read, for what its answer says about the calls left today."""
        ...

    def page(self, account: str, obj: str, rid: str) -> str:
        """Where a person opens a record in the CRM."""
        ...


MERGERS: dict[str, Merger] = {}


@dataclass(frozen=True)
class Plan:
    run_id: str
    fixes: list[dict[str, Any]]
    pairs: list[Pair]
    blocked: list[tuple[Pair, str]]
    replaced: int  # values held only by a record merged away, that the merged record won't keep
    counts: Mapping[str, int]
    left_out: list[str]  # corrections not in the plan, by name, with why
    waiting: int  # pairs with a yes for the next plan, when the business set a number for one run


@dataclass
class Outcome:
    run_id: str
    status: str  # applied | stopped | tried (a trial that went well, with the rest still to do)
    fixes: Mapping[str, int]
    merges: Counter[str] = field(default_factory=Counter)
    reason: str = ""


# --- the plan ------------------------------------------------------------------------------------------------------


def approver(settings: Mapping[str, str]) -> str:
    """The person at the business who may approve a cleanup (setting `approver`)."""
    name = " ".join(settings.get("approver", "").split())
    if not name:
        raise wb.WritebackError("name who may approve a cleanup first: connect again with --setting approver=\"...\"")
    return name


def check_pairs(pairs: Sequence[Pair], declined: Sequence[Pair], changes: Iterable[wb.Change], crm: str,
                limit: int, valid: Callable[[str], bool]) -> None:  # fmt: skip
    """Refuse a set of yeses that can't be carried out one pair at a time, in any order."""
    if pairs and not limit:
        raise wb.WritebackError("merging is off for this business: set max_merges to all, or to how many pairs one "
                                "cleanup may merge")  # fmt: skip
    if not all(valid(i) for p in pairs for i in (p.keep, p.merge)):
        raise wb.WritebackError(f"a merge names a record id that is not one of {crm}'s")
    changes = list(changes)
    for obj in RECORD:  # HubSpot numbers each kind on its own, so company 7 and contact 7 have nothing to do together
        _check_kind(obj, [p for p in pairs if p.object == obj], [p for p in declined if p.object == obj],
                    {c.record_id.removeprefix(f"{crm}:"): c.record_id for c in changes if c.object == obj})  # fmt: skip


def _check_kind(obj: str, pairs: Sequence[Pair], declined: Sequence[Pair], corrected: Mapping[str, str]) -> None:
    gone = Counter(p.merge for p in pairs)
    if twice := sorted(i for i, n in gone.items() if n > 1):
        raise wb.WritebackError(f"{RECORD[obj]} {twice[0]} would be merged into two others: say yes to one")
    into = {p.merge: p.keep for p in in_turn(pairs)}  # each record -> the one it ends up in
    for i in (*into, *(p.keep for p in pairs)):
        end = i
        while into.get(end, end) != end:
            end = into[end]
        into[i] = end
    if odd := [p for p in declined if p.keep in into and into[p.keep] == into.get(p.merge)]:
        raise wb.WritebackError(f"{PLURAL[obj]} {odd[0].keep} and {odd[0].merge} got a no, now or in an earlier month, "
                                f"but the yeses would make them one record, {into[odd[0].keep]}: change one of the "
                                "answers")  # fmt: skip
    if lost := sorted(corrected[i] for i in set(corrected) & set(gone)):
        raise wb.WritebackError(f"{lost[0]} would be corrected and then merged away: correct the record that is kept")


def in_turn(pairs: Sequence[Pair]) -> list[Pair]:
    """The pairs of one kind so that whatever goes into a record comes before that record goes into another. Someone who
    says yes to every pair of a company kept three or four times says both."""
    out, rest = list[Pair](), list(pairs)
    while rest:
        keeps = {p.keep for p in rest}
        if not (first := [p for p in rest if p.merge not in keeps]):
            raise wb.WritebackError(f"the yeses to {RECORD[rest[0].object]} {rest[0].keep} go round in a circle: swap "
                                    "one of them back, or say no to it")  # fmt: skip
        out, rest = out + first, [p for p in rest if p.merge in keeps]
    return out


def from_the_top(pairs: Sequence[Pair]) -> list[Pair]:
    """The pairs of one kind so that a record goes into another before what was to go into it does: with yeses to C into
    B and to B into A, first B goes into A and then C does. A's values win, then B's. The order is kept otherwise."""
    into, out = {p.merge: p.keep for p in pairs}, list[tuple[int, Pair]]()
    for p in in_turn(pairs):  # refuses a circle
        depth, i = 0, p.keep
        while i in into:
            depth, i = depth + 1, into[i]
        out.append((depth, p))
    return [p for _, p in sorted(out, key=lambda x: x[0])]


def going_with(p: Pair, gone: Mapping[str, Pair]) -> Pair:
    """The pair, or where its own kept record went into another, the one that joins it to that one."""
    if (first := gone.get(p.keep)) is None:
        return p
    return Pair(first.keep, p.merge, first.keep_name, p.merge_name, p.suggestion, p.why, p.object, p.keep, p.keep_name)


def _same(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def title(s: Snapshot, obj: str = "accounts") -> str:
    """The record's name, however the CRM spells the field, or for a person without one their address."""
    v = s.values
    if obj in ("contacts", "leads"):
        return v.get("Name") or " ".join(x for x in (v.get("firstname"), v.get("lastname")) if x) or v.get("email", "")
    return v.get("name" if obj == "accounts" else "dealname") or v.get("Name", "")


def says_no(value: str) -> bool:
    """Whether any words in a value ask to be left alone, for a CRM field or a cell of a file."""
    return bool(csv_send.SAYS_SO.match(csv_files.squash(value)) or LEAVE.search(re.sub(r"[\W_]+", " ", value.lower())))


def _plain(field: str) -> str:
    return csv_files.squash(re.sub(r"__c\Z", "", field))  # Salesforce ends a business's own fields so


def is_no_field(field: str) -> bool:
    """Whether a yes in this field means "leave me alone"."""
    return bool(NO_FIELD.search(_plain(field)))


def about_consent(field: str) -> bool:
    return is_no_field(field) or bool(csv_send.OPT_IN.search(_plain(field)))


def asks(field: str, value: str) -> bool:
    """Whether a value asks to be left alone: in any words, as anything but a no where a yes would mean that, or as
    anything but a yes where a person says they may be contacted."""
    return says_no(value) or csv_send.holds(_plain(field), value, NO_FIELD)


def said_no(keep: Snapshot, merge: Snapshot, carried: Collection[str] = ()) -> str | None:
    """Why merging would lose a "leave me alone": the second record says it, and the first one's own value would win.
    `carried` are the fields where the yes is carried over."""
    lost = [n for n, v in sorted(merge.values.items()) if n not in carried and asks(n, v)
            and ((was := keep.values.get(n, "")) or v == "true") and not asks(n, was)]  # fmt: skip
    # The same campaign with another status, such as Unsubscribed: only one of the two may stay.
    lost += [k for k, ids in sorted(merge.links.items()) if LABELLED in k and says_no(k.split(LABELLED)[1])
             and set(ids) & set(keep.links.get(k.split(LABELLED)[0], ())) - set(keep.links.get(k, ()))]  # fmt: skip
    if not lost:
        return None
    return (f"the one merged away asks to be left alone ({lost[0]}) and the one that stays doesn't: keep that one "
            "instead, or mark both")  # fmt: skip


def blocked(p: Pair, found: Mapping[str, Snapshot], group: Sequence[str] = ()) -> str | None:
    """Why this pair must not be merged, whatever the person said, or None. `group` are the other records merging into
    the same one."""
    if p.keep not in found or p.merge not in found:
        return "a record is no longer in the CRM"
    keep, merge, many = found[p.keep], found[p.merge], PLURAL[p.object]
    if not _same(title(keep, p.object), p.keep_name) or not _same(title(merge, p.object), p.merge_name):
        return f"a {RECORD[p.object]} was renamed after the list was made"
    # A record already merging into the same one counts too: the pairs of a group end up as one.
    if any(p.merge in _own(found[i], many) or i in _own(merge, many) for i in (p.keep, *group)):
        return ("the two companies are linked as parent and child" if many == FAMILY else
                f"the two {many} are linked to each other")  # fmt: skip
    parents = [{i for k, ids in s.links.items() if k.startswith(FAMILY + LABELLED) and "parent" in k.lower()
                for i in ids} for s in (keep, *(found[i] for i in group), merge)]  # fmt: skip
    if many == FAMILY and parents[-1] and any(p and p != parents[-1] for p in parents[:-1]):
        return "the two companies have different parent companies, and one would be lost"
    return None


def _own(s: Snapshot, many: str) -> set[str]:
    """The records of its own kind that a record is linked to, whatever the link is called."""
    return {i for k, ids in s.links.items() if k.split(LABELLED)[0] == many for i in ids}


def followed(s: Snapshot, now_id: NowId) -> Snapshot:
    """The record with each one it names or is linked to by the id that record has now, since our merges change some.
    For comparing only: the files keep what the CRM answered."""
    return Snapshot({n: now_id("accounts" if n == COMPANY_FIELD else "", v) for n, v in s.values.items()},
                    {k: in_order({now_id(OF_KIND.get(k.split(LABELLED)[0], ""), i) for i in ids})
                     for k, ids in s.links.items()})  # fmt: skip


def tested(adapter: wb.Adapter, links: Callable[[Client, str], None]) -> Any:
    """A connection test that also reads everything a merge needs, once merging is on."""
    first = wb.test(adapter)

    def test(client: Client, secrets: Mapping[str, str], settings: Mapping[str, str]) -> str:
        said = first(client, secrets, settings)
        if wb.max_merges(settings):
            try:
                for obj in wb.merge_records(settings, adapter.merges):
                    links(client, obj)
            except wb.WritebackError as err:
                raise ig.IntegrationError(str(err)) from None
        return said

    return test


def in_order(ids: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted(ids, key=_order))


def _apart(keep: Snapshot, merge: Snapshot, rules: Mapping[str, Any]) -> set[str]:
    """Fields the kept record has empty and must not get from the other: half of another address beside its own, an
    amount in another currency, a number that is the other record's own."""
    return {n for n in rules.get("numbered", ()) if n in merge.values} | {
        n for group in rules.get("together", ()) for n in group if n not in keep.values and any(
            m in keep.values and not _same(keep.values[m], merge.values.get(m, "")) for m in group)}  # fmt: skip


def _noes(s: Snapshot, rules: Mapping[str, Any]) -> dict[str, str]:
    return {n: "true" for n in rules.get("said_no", ()) if s.values.get(n) == "true"}


def expected(keep: Snapshot, merge: Snapshot, editable: Mapping[str, bool],
             rules: Mapping[str, Any]) -> tuple[Snapshot, dict[str, str]]:  # fmt: skip
    """The record a merge should leave, and the values it won't: the kept record's value wins, a field it has empty is
    filled from the other unless the CRM's `rules` keep the two apart, a "leave me alone" on either stays, and
    everything linked to either is linked to it (with the kept record's labels)."""
    apart, numbered, noes = _apart(keep, merge, rules), rules.get("numbered", ()), _noes(merge, rules)
    replaced = {n: v for n, v in merge.values.items() if (editable.get(n) or n in numbered) and n not in noes
                and (n in apart or n in keep.values) and keep.values.get(n) != v}  # fmt: skip
    links = {k: in_order({*keep.links.get(k, ()), *(() if LABELLED in k else merge.links.get(k, ()))})
             for k in sorted({*keep.links, *(k for k in merge.links if LABELLED not in k)})}  # fmt: skip
    values = {**{n: v for n, v in merge.values.items() if n not in apart}, **keep.values, **noes}
    return Snapshot(values, links), replaced


def _order(rid: str) -> tuple[int, str]:
    return len(rid), rid


def plan(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, pairs: Sequence[Pair],
         declined: Sequence[Pair], changes: Sequence[wb.Change], *, client: Client, runs: Path,
         now: datetime | None = None, pace: Pace | None = None) -> Plan:  # fmt: skip
    """Save every affected record and store what would be changed. Sends nothing."""
    c = wb.connection(conn, tenant, adapter.crm)
    approver(c.settings)
    if not pairs and not changes:
        raise wb.WritebackError("no row says yes, so there is nothing to clean")
    if any(ch.value is None or not str(ch.value).strip() for ch in changes):
        raise wb.WritebackError("a cleanup never empties a field")
    limit = wb.max_merges(c.settings)
    check_pairs(pairs, declined, changes, adapter.crm, limit, adapter.valid_id)
    if off := sorted({p.object for p in pairs} - set(wb.merge_records(c.settings, adapter.merges))):
        raise wb.WritebackError(f"{PLURAL[off[0]]} are not among the records this business merges (merge_records)")
    pace = pace or Pace()
    go: list[Pair] = []
    stop: list[tuple[Pair, str]] = []
    parts: dict[str, dict[str, Any]] = {}
    found: dict[str, dict[str, Snapshot]] = {}
    waiting, now_id = 0, now_ids(conn, tenant, adapter.crm)
    for obj in RECORD:
        if mine := [p for p in pairs if p.object == obj]:
            # Companies merged earlier in this run are one by the time their people and deals are.
            sight = pace.read(partial(_Sight, MERGERS[adapter.crm], client, obj, mine))
            yes, no, left = sight.sort(mine, limit - len(go), now_id, pace)
            for p in yes:
                now_id.moved(p.object, p.merge, p.keep)
            go, stop, waiting = go + yes, stop + no, waiting + left
            if yes:
                found[obj] = {i: sight.found[i] for p in yes for i in (p.keep, p.merge)}
                parts[obj] = {**sight.part(), "records": {i: asdict(s) for i, s in found[obj].items()}}
    names = {(ch.object, ch.record_id.split(":", 1)[-1]): ch.name for ch in changes}
    whys = {(ch.object, ch.record_id.split(":", 1)[-1], ch.field): {"why": ch.why, "sure": ch.sure} for ch in changes}
    now = now or datetime.now(UTC)  # once it is read: a big CRM can make it wait a day for more calls
    made = wb.preview(conn, tenant, adapter, changes, client=client, now=now, cleanup=True)
    if made.dropped:
        why = ", ".join(f"{k} {made.counts[k]}" for k in wb.DROPPED if made.counts[k])
        bad = "; ".join(_left_out(made, names)[:5])
        raise wb.WritebackError(f"{made.dropped} correction(s) can't be written ({why}): fix those rows and plan again"
                                + (f". {bad}" if bad else ""))  # fmt: skip
    account = wb.run(conn, tenant, made.run_id)["account"]
    folder = runs / made.run_id
    folder.mkdir(parents=True)
    data = {"run_id": made.run_id, "crm": adapter.crm, "account": account, "made_at": wb.stamp(now),
            "merges": [asdict(p) for p in go], "parts": parts,
            "corrections": [{**{k: r[k] for k in ("object", "record_id", "field", "before")},
                             **whys[r["object"], r["record_id"], r["field"]],
                             "name": names[r["object"], r["record_id"]]} for r in made.rows]}  # fmt: skip
    with (folder / BEFORE).open("w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
        to_disk(f)
    if load(folder) != (found, data):  # read back from the disk, not trusted from memory
        raise wb.WritebackError("the before file could not be read back as it was saved: nothing was stored")
    saved = [(obj, i, s) for obj, some in found.items() for i, s in some.items()]
    review_lists.save(folder / BEFORE_CSV, SAVED_HEADER,
                      [*_lines(saved), *(_line(r, r["before"], names) for r in made.rows)])  # fmt: skip
    after, replaced = _after(go, found, data, made.rows)
    review_lists.save(folder / AFTER_CSV, AFTER_HEADER, after)
    files = {n: sha256_file(folder / n) for n in (BEFORE, BEFORE_CSV, AFTER_CSV)}
    with conn:
        conn.execute("INSERT INTO crm_cleanups (tenant, run_id, crm, status, files) VALUES (?, ?, ?, 'planned', ?)",
                     (tenant, made.run_id, adapter.crm, json.dumps(files, sort_keys=True)))  # fmt: skip
        rows = [(p, "planned", None) for p in go] + [(p, "blocked", why) for p, why in stop]
        rows += [(p, "declined", None) for p in declined]
        conn.executemany("INSERT INTO crm_merges (tenant, run_id, crm, object, position, keep_id, merge_id, status, "
                         "detail, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         [(tenant, made.run_id, adapter.crm, p.object, n, p.keep, p.merge, status, why, wb.stamp(now))
                          for n, (p, status, why) in enumerate(rows)])  # fmt: skip
        ig.log_event(conn, tenant, c.provider.name, "cleanup planned",
                     f"{made.run_id}: {len(made.rows)} corrections, {len(go)} merges, {len(stop)} blocked")  # fmt: skip
    return Plan(made.run_id, made.rows, go, stop, replaced, dict(made.counts), _left_out(made, names),
                waiting)  # fmt: skip


class _Sight:
    """What this connection sees of one kind of record, and which of its pairs may be merged."""

    def __init__(self, merger: Merger, client: Client, obj: str, pairs: Sequence[Pair]) -> None:
        self.merger, self.client, self.obj = merger, client, obj
        self.editable, self.rules = merger.fields(client, obj), merger.rules(client, obj)
        self.refuses = merger.refuses(client, obj)
        self.more, self.unread = _kinds(merger, client, obj, pairs)
        self.found: dict[str, Snapshot] = {}

    def part(self) -> dict[str, Any]:
        """What the files were made with, beside the records themselves."""
        return {"editable": self.editable, "rules": self.rules, "links_read": self.more, "links_not_read": self.unread,
                "decides": dict(self.merger.decides.get(self.obj, {}))}  # fmt: skip

    def why_not(self, keep: Snapshot, merge: Snapshot) -> str | None:
        """The CRM's own reasons, and a "leave me alone" that would be lost."""
        return self.refuses(keep, merge) or said_no(keep, merge, self.rules.get("said_no", ()))

    def no_longer(self, p: Pair, keep: Snapshot, merge: Snapshot) -> str | None:
        """Why a yes to two people or deals no longer stands, by what the CRM says of them and their companies now."""
        return None if p.object == "accounts" else twins.no_longer(self.merger.crm, p, keep, merge)

    def read(self, ids: Sequence[str], pace: Pace) -> dict[str, Snapshot]:
        return read_all(self.merger, self.client, self.obj, ids, sorted(self.editable), self.more, pace)

    def sort(self, waiting: Sequence[Pair], room: int, now_id: NowId,
             pace: Pace) -> tuple[list[Pair], list[tuple[Pair, str]], int]:  # fmt: skip
        """The pairs to merge, those never to be, with why, and how many are left for the next plan."""
        go: list[Pair] = []
        stop: list[tuple[Pair, str]] = []
        gone: dict[str, Pair] = {}  # by the record merged away
        groups: dict[str, list[str]] = {}
        waiting, seen = from_the_top(waiting), dict[str, Snapshot]()
        while waiting and len(go) < room:
            # A blocked pair doesn't use up the limit: the next one takes its place.
            some, waiting = waiting[:room - len(go)], waiting[room - len(go):]
            new = self.read(in_order({i for p in some for i in (p.keep, p.merge)} - set(self.found)), pace)
            self.found |= new
            seen |= {i: followed(s, now_id) for i, s in new.items()}
            # A company's own parents are compared as they are now, since the CRM would refuse the merge as it is now.
            now = self.found if self.obj == "accounts" else seen
            for p in some:
                asked, p = p, going_with(p, gone)
                group = groups.setdefault(p.keep, [])
                why = blocked(p, seen, group) or next(
                    (w for i in (p.keep, *group) if (w := self.why_not(now[i], now[p.merge]))), None,
                ) or self.no_longer(asked, seen[asked.keep], seen[p.merge])  # fmt: skip
                if why is None:
                    go.append(p)
                    group.append(p.merge)
                    gone[p.merge] = p
                else:
                    stop.append((p, why))
        return go, stop, len(waiting)


def read_all(merger: Merger, client: Client, obj: str, ids: Sequence[str], names: Sequence[str], more: Sequence[str],
             pace: Pace) -> dict[str, Snapshot]:  # fmt: skip
    """Records as they are now, however many, with a look at the CRM's calls for the day now and then."""
    out: dict[str, Snapshot] = {}
    for i in range(0, len(ids), AT_A_TIME):
        pace.ready()
        out |= pace.read(partial(merger.snapshot, client, obj, ids[i:i + AT_A_TIME], names, more))
    return out


def _kinds(merger: Merger, client: Client, obj: str, pairs: Sequence[Pair]) -> tuple[list[str], list[str]]:
    """The kinds of link this key can read, tried on a record that is still there: one that is gone answers like a
    kind the key can't read, and its links would be left out of every record's file."""
    for i in dict.fromkeys(i for p in pairs for i in (p.keep, p.merge)):
        if merger.now_at(client, obj, i) == i:
            out = merger.kinds(client, obj, i)
            if merger.now_at(client, obj, i) == i:
                return out
    return [], []  # every pair is blocked: there is nothing to read


def _left_out(made: wb.Preview, names: Mapping[tuple[str, str], str]) -> list[str]:
    return [f"{RECORD[obj]} {names[obj, rid]} (id {rid}), {name}: {why}" for obj, rid, name, why in made.named]


def to_disk(f: IO[Any]) -> None:
    """Past the system's own cache too, so a power cut can't take it."""
    f.flush()
    os.fsync(f.fileno())


# --- the saved files -----------------------------------------------------------------------------------------------


def load(folder: Path) -> tuple[dict[str, dict[str, Snapshot]], dict[str, Any]]:
    """The records in a run's before file, by kind and id, and the whole file."""
    try:
        data = json.loads((folder / BEFORE).read_text(encoding="utf-8"))
        if "parts" not in data:  # saved when only companies were merged
            data["parts"] = {"accounts": {k: data.pop(k) for k in OLD_PART}} if data["merges"] else {}
        out: dict[str, dict[str, Snapshot]] = {}
        for obj, part in data["parts"].items():
            for r in part["records"].values():  # JSON has no tuples: back to the form they were saved from
                r["links"] = {k: tuple(v) for k, v in r["links"].items()}
            out[obj] = {i: _whole(r) for i, r in part["records"].items()}
        return out, data
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise wb.WritebackError(f"{folder / BEFORE} is missing or can't be read") from None


def saved_files(conn: sqlite3.Connection, tenant: str, run_id: str) -> dict[str, str]:
    """The before and after files by name, with the SHA-256 each had when it was saved."""
    return dict(json.loads(_cleanup(conn, tenant, run_id)["files"]))


def check_files(conn: sqlite3.Connection, tenant: str, run_id: str, folder: Path) -> None:
    """The before and after files are still where they were saved, byte for byte, or nothing may be sent."""
    for name, digest in saved_files(conn, tenant, run_id).items():
        path = folder / name
        if not path.is_file():
            raise wb.WritebackError(f"{path} is missing, so nothing was sent: plan the cleanup again")
        if sha256_file(path) != digest:
            raise wb.WritebackError(f"{path} changed after it was saved, so nothing was sent: plan the cleanup again")


def _lines(records: Iterable[tuple[str, str, Snapshot]]) -> list[tuple[object, ...]]:
    out: list[tuple[object, ...]] = []
    for obj, rid, s in records:
        head = (RECORD[obj], rid, title(s, obj))
        out += [(*head, "field", n, v) for n, v in sorted(s.values.items())]
        out += [(*head, "linked", kind, i) for kind, ids in sorted(s.links.items()) for i in ids]
    return out


def _line(row: Mapping[str, Any], value: str | None, names: Mapping[tuple[str, str], str]) -> tuple[object, ...]:
    head = RECORD[row["object"]], row["record_id"], names.get((row["object"], row["record_id"]), "")
    return *head, "field", row["field"], value or ""


def names_in(data: Mapping[str, Any]) -> dict[tuple[str, str], str]:
    """Whose record each correction in a before file is for."""
    return {(r["object"], r["record_id"]): r["name"] for r in data["corrections"]}


def _after(pairs: Sequence[Pair], found: Mapping[str, Mapping[str, Snapshot]], data: Mapping[str, Any],
           fixes: Sequence[Mapping[str, Any]]) -> tuple[list[tuple[object, ...]], int]:  # fmt: skip
    """The after file's rows: every value the change leaves, beside the value it replaces."""
    out: list[tuple[object, ...]] = []
    replaced = 0
    for obj, part in data["parts"].items():
        some, n = _after_of(obj, [p for p in pairs if p.object == obj], found[obj], part, fixes)
        out, replaced = out + some, replaced + n
    names = names_in(data)
    out += [(*_line(r, r["after"], names), r["before"] or "", r["record_id"]) for r in fixes]
    return out, replaced


def _after_of(obj: str, pairs: Sequence[Pair], found: Mapping[str, Snapshot], part: Mapping[str, Any],
              fixes: Sequence[Mapping[str, Any]]) -> tuple[list[tuple[object, ...]], int]:  # fmt: skip
    fixed: dict[str, dict[str, str]] = {}
    for r in fixes:
        if r["object"] == obj:
            fixed.setdefault(r["record_id"], {})[_spelled(r["field"], part["editable"])] = r["after"]
    rules = part["rules"]
    out: list[tuple[object, ...]] = []
    replaced = 0
    groups: dict[str, list[str]] = {}
    for p in pairs:
        groups.setdefault(p.keep, []).append(p.merge)
    for keep, group in groups.items():
        result = Snapshot({**found[keep].values, **fixed.get(keep, {})}, found[keep].links)
        lost: list[tuple[str, str, str]] = []
        for merge in group:
            result, gone = expected(result, found[merge], part["editable"], rules)
            lost += [(n, v, merge) for n, v in sorted(gone.items())]
        for n, v, merge in lost:  # once all are merged: a later one can fill what an earlier one could not
            kept = result.values.get(n, "")
            if rule := part["decides"].get(n):
                kept = _ruled(rule, f"{kept} or {v}")
            out.append((RECORD[obj], keep, title(result, obj), "field", n, kept, v, merge))
        replaced += len(lost)
        told = {n for n, _, _ in lost}
        for *who, what, col, value in _lines([(obj, keep, result)]):
            if col in told:
                continue
            cell = value  # a rule can change even a value the two records agree on
            if what == "field" and not part["editable"].get(str(col)) and col not in (
                    *rules.get("numbered", ()), *rules.get("said_no", ())):  # fmt: skip
                both = dict.fromkeys(found[i].values.get(str(col), "") for i in (keep, *group))
                cell = _ruled(part["decides"].get(str(col), WORKED_OUT), " or ".join(v for v in both if v))
            elif what == "field" and (rule := part["decides"].get(str(col))):
                cell = _ruled(rule, str(value))
            out.append((*who, what, col, cell, "", ""))
    return out, replaced


def _spelled(name: str, editable: Mapping[str, bool]) -> str:
    """A field the way the CRM spells it: Salesforce takes any mix of capitals in a business's list."""
    return next((n for n in editable if n.casefold() == name.casefold()), name)


WORKED_OUT = "it sets this field itself, and may work out a new value"  # a count or a date


def _ruled(rule: str, values: str) -> str:
    return f"decided by the CRM ({rule}): {values}"


def after_rows(conn: sqlite3.Connection, tenant: str, run_id: str, folder: Path) -> list[dict[str, object]]:
    """What the after file says, by column, worked out again from the before file (which has no spreadsheet quoting)."""
    check_files(conn, tenant, run_id, folder)
    before, data = load(folder)
    return [dict(zip(AFTER_HEADER, r, strict=True)) for r in _after_now(conn, tenant, run_id, before, data)]


def _after_now(conn: sqlite3.Connection, tenant: str, run_id: str, before: Mapping[str, Mapping[str, Snapshot]],
               data: Mapping[str, Any]) -> list[tuple[object, ...]]:  # fmt: skip
    """The after file's rows, without the merges and corrections the manager skipped: a record can then end up with
    other values."""
    out = {(m["object"], m["merge_id"]) for m in merges(conn, tenant, run_id) if skipped(m)}
    return _after([p for p in (Pair(**p) for p in data["merges"]) if (p.object, p.merge) not in out], before, data,
                  [r for r in wb.rows(conn, tenant, run_id, *wb.STATUSES) if not skipped(r)])[0]  # fmt: skip


def skipped(row: Mapping[str, Any]) -> bool:
    """Whether the manager left this merge or correction out."""
    return str(row["detail"]).startswith(SKIPPED)


def status(row: Mapping[str, Any]) -> str:
    """Where a merge or correction stands, with one the manager left out as `blocked`."""
    return "blocked" if skipped(row) else str(row["status"])


def outcome(row: Mapping[str, Any]) -> str:
    """How a merge or correction ended, for the person who approved it."""
    return OUTCOMES[status(row)]


# --- apply ---------------------------------------------------------------------------------------------------------


def _cleanup(conn: sqlite3.Connection, tenant: str, run_id: str) -> dict[str, Any]:
    wb.run(conn, tenant, run_id)  # refuses a bad or unknown run id
    row = conn.execute("SELECT * FROM crm_cleanups WHERE tenant = ? AND run_id = ?", (tenant, run_id)).fetchone()
    if row is None:
        raise wb.WritebackError(f"run {run_id} is not a cleanup")
    return dict(row)


def merges(conn: sqlite3.Connection, tenant: str, run_id: str) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM crm_merges WHERE tenant = ? AND run_id = ? ORDER BY position",
                                          (tenant, run_id))]  # fmt: skip


def run_status(conn: sqlite3.Connection, tenant: str, run_id: str) -> str:
    return str(_cleanup(conn, tenant, run_id)["status"])


def skip(conn: sqlite3.Connection, tenant: str, run_id: str, folder: Path, items: Iterable[Sequence[str]],
         why: str) -> None:  # fmt: skip
    """Leave merges and corrections out of a stored plan, and write the after file again without them. A merge is named
    by its kind and the record that would go, and takes along any that was only to go with it; a correction by its kind,
    record and field. The caller's transaction holds it. A skip says nothing about whether two are one, or what a value
    should be, so next month's list asks again."""
    check_files(conn, tenant, run_id, folder)
    before, data = load(folder)
    items = list(items)
    out = {(str(i[0]), str(i[1])): why for i in items if len(i) == 2}
    conn.executemany("UPDATE crm_writes SET status = 'skipped_changed', detail = ?, at = ? WHERE tenant = ? AND run_id "
                     "= ? AND object = ? AND record_id = ? AND field = ? AND status = 'planned'",
                     [(why, wb.stamp(datetime.now(UTC)), tenant, run_id, *i) for i in items if len(i) == 3])
    for p in data["merges"]:  # in the order they are made: a record goes after the one it goes along with
        if (p["object"], p.get("via")) in out:
            out.setdefault((p["object"], p["merge"]), f"{why}: it was to go with record {p['via']}")
    conn.executemany("UPDATE crm_merges SET status = 'blocked', detail = ?, at = ? WHERE tenant = ? AND run_id = ? AND "
                     "object = ? AND merge_id = ? AND status = 'planned'",
                     [(said, wb.stamp(datetime.now(UTC)), tenant, run_id, *key) for key, said in out.items()])
    if items:
        review_lists.save(folder / AFTER_CSV, AFTER_HEADER, _after_now(conn, tenant, run_id, before, data))
        files = saved_files(conn, tenant, run_id) | {AFTER_CSV: sha256_file(folder / AFTER_CSV)}
        conn.execute("UPDATE crm_cleanups SET files = ? WHERE tenant = ? AND run_id = ?",
                     (json.dumps(files, sort_keys=True), tenant, run_id))  # fmt: skip


def last_declined(conn: sqlite3.Connection, tenant: str, crm: str) -> set[tuple[str, frozenset[str]]]:
    """The pairs whose latest answer was no, in either order: next month's list starts them at no."""
    latest = {(r["object"], frozenset((r["keep_id"], r["merge_id"]))): r["status"] for r in conn.execute(
        "SELECT object, keep_id, merge_id, status FROM crm_merges WHERE tenant = ? AND crm = ? ORDER BY run_id",
        (tenant, crm))}  # fmt: skip
    now_id = now_ids(conn, tenant, crm)
    return {(obj, frozenset(now_id(obj, i) for i in pair)) for (obj, pair), status in latest.items()
            if status == "declined"}  # fmt: skip


class NowIds:
    """Which record an id stands for since our merges, by kind: one can give the kept record a new id, and an answer
    about the old one still holds. A Salesforce id is one record, whatever its kind; HubSpot numbers each on its own."""

    def __init__(self, crm: str) -> None:
        self.apart = crm != "salesforce"
        self.to: dict[tuple[str, str], str] = {}

    def moved(self, obj: str, i: str, to: str) -> None:
        if i != to:
            self.to[obj if self.apart else "", i] = to

    def __call__(self, obj: str, i: str) -> str:
        for _ in self.to:
            was, i = i, self.to.get((obj if self.apart else "", i), i)
            if was == i:
                break
        return i


def now_ids(conn: sqlite3.Connection, tenant: str, crm: str) -> NowIds:
    out = NowIds(crm)
    at: dict[tuple[str, ...], str] = {}  # a run writes every merge of a group under the id it was kept by at the start
    for r in conn.execute("SELECT run_id, object, keep_id, merge_id, result_id FROM crm_merges WHERE tenant = ? AND "
                          "crm = ? AND result_id IS NOT NULL ORDER BY run_id, position", (tenant, crm)):  # fmt: skip
        group, obj = (r["run_id"], r["object"], r["keep_id"]), r["object"]
        # An id that stayed is left out: runs are in the order they were planned, and a later one may have moved it.
        for i in (r["keep_id"], r["merge_id"], at.get(group, r["keep_id"])):
            out.moved(obj, i, r["result_id"])
        at[group] = r["result_id"]
    return out


def now_ids_in(db: Path, crm: str) -> NowId:
    """The same, for the sync: over every business in the cleanup's own database, or nothing moved when there is none
    to read. The sync then counts our merges as deletions, and stops sooner rather than later."""
    each: list[NowId] = []
    if db.is_file():
        with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(db)) as conn:
            conn.row_factory = sqlite3.Row
            tenants = conn.execute("SELECT DISTINCT tenant FROM crm_merges WHERE crm = ?", (crm,)).fetchall()
            each = [now_ids(conn, r["tenant"], crm) for r in tenants]
    return lambda obj, i: next((now for f in each if (now := f(obj, i)) != i), i)


def check_apply(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, folder: Path, *,
                now: datetime | None = None) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """The run, its corrections and its merges, if it may be applied now (before anyone is asked). For one that stopped
    part way, what is left of it."""
    check_files(conn, tenant, run_id, folder)
    all_of = merges(conn, tenant, run_id)
    return _check_all(conn, tenant, adapter, run_id, all_of, now or datetime.now(UTC))


def _check_all(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, all_of: list[dict[str, Any]],
               now: datetime) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:  # fmt: skip
    todo = [m for m in all_of if m["status"] == "planned"]
    if todo and wb.run(conn, tenant, run_id)["status"] != "previewed":
        return _check_rest(conn, tenant, adapter, run_id, all_of, now), [], todo
    r, fixes = wb.check_apply(conn, tenant, adapter, run_id, now=now, cleanup=True, hours=GO_ON_DAYS * 24)
    if not fixes and not todo:
        raise wb.WritebackError(f"run {run_id} has nothing to change")
    return r, fixes, todo


def rest(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str) -> int:
    """How many merges a run that had its yes can still go on with, by the journal: 0 when only a new list helps. Its
    files are looked at when it does."""
    if run_status(conn, tenant, run_id) not in ("stopped", "applied"):
        return 0
    try:
        return len(_check_all(conn, tenant, adapter, run_id, merges(conn, tenant, run_id), datetime.now(UTC))[2])
    except (wb.WritebackError, ig.IntegrationError):  # the second: the connection is gone
        return 0


def _check_rest(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str,
                all_of: Sequence[Mapping[str, Any]], now: datetime) -> dict[str, Any]:  # fmt: skip
    """Whether a run that stopped part way may go on. Its corrections were sent once, before the first merge."""
    r, c = wb.run(conn, tenant, run_id), wb.connection(conn, tenant, adapter.crm)
    if run_status(conn, tenant, run_id) == "applying":
        raise wb.WritebackError(f"run {run_id} was cut off: check what it did first (--check {run_id})")
    if any(m["status"] in ("sending", "merged_check") for m in all_of):
        raise wb.WritebackError(f"a merge of run {run_id} needs a look before it goes on: check it (--check {run_id}). "
                                "If it still needs one, look at the record in the CRM, then make a new list")
    if r["status"] != "applied" or wb.rows(conn, tenant, run_id, "planned", "sending", "failed"):
        raise wb.WritebackError(f"not every correction of run {run_id} was written: plan the cleanup again")
    if r["settings_sha256"] != wb.digest(c):
        raise wb.WritebackError(f"the write-back settings changed after run {run_id}: plan the cleanup again")
    if datetime.fromisoformat(r["made_at"].replace("Z", "+00:00")) < now - timedelta(days=GO_ON_DAYS):
        raise wb.WritebackError(f"run {run_id} is older than {GO_ON_DAYS} days: make a new list")
    return r


def _set(conn: sqlite3.Connection, m: dict[str, Any], status: str, detail: str | None = None,
         result: str | None = None) -> None:  # fmt: skip
    m |= {"status": status, "detail": detail, "result_id": result or m["result_id"]}
    with conn:
        conn.execute("UPDATE crm_merges SET status = ?, detail = ?, result_id = ?, at = ? WHERE tenant = ? AND "
                     "run_id = ? AND object = ? AND keep_id = ? AND merge_id = ?",
                     (status, detail, m["result_id"], wb.stamp(datetime.now(UTC)), m["tenant"], m["run_id"],
                      m["object"], m["keep_id"], m["merge_id"]))  # fmt: skip


def _finish(conn: sqlite3.Connection, tenant: str, run_id: str, status: str) -> None:
    with conn:
        conn.execute("UPDATE crm_cleanups SET status = ?, finished_at = ? WHERE tenant = ? AND run_id = ?",
                     (status, wb.stamp(datetime.now(UTC)), tenant, run_id))  # fmt: skip


def changed(was: Snapshot, now: Snapshot, editable: Mapping[str, bool], ours: Iterable[str] = (),
            merged: Collection[str] = ()) -> bool:  # fmt: skip
    """Whether a person changed a record: a field they can edit, or anything linked to it, except that a new note, call
    or email doesn't count. `ours` are the fields this run has just corrected, and `merged` the records our own merges
    left: a CRM may drop a label such as "Primary" on the way to one, or name it as the person's company."""
    names = {n for n in {*was.values, *now.values} if editable.get(n)} - set(ours)
    if was.values.get(COMPANY_FIELD) in merged:
        names -= {COMPANY_FIELD}
    before, after = ({k: set(ids) - (set(merged) if LABELLED in k else set()) for k, ids in s.links.items()}
                     for s in (was, now))  # fmt: skip
    return any(was.values.get(n) != now.values.get(n) for n in names) or any(
        before.get(k, set()) - after.get(k, set())
        or (k.split(LABELLED)[0] not in ACTIVITY and after.get(k, set()) - before.get(k, set()))
        for k in {*before, *after})


def missing(sources: Sequence[Snapshot], result: Snapshot | None, part: Mapping[str, Any], own: Iterable[str], *,
            strict: bool = True) -> str | None:  # fmt: skip
    """What the merged record should hold and doesn't, as counts, or None. `sources` are the kept record, then each one
    merged into it. `strict` also counts a value that isn't the one the after file promised, unless the CRM has its own
    rule for the field; it is off for a later check, when a person may have edited it since."""
    if result is None:
        return "the merged record was not found"
    want, editable, rules = sources[0], part["editable"], part["rules"]
    noes = _noes(want, rules)
    for s in sources[1:]:
        noes |= _noes(s, rules)
        want, _ = expected(want, s, editable, rules)
    if quiet := sorted(n for n in noes if result.values.get(n) != "true"):
        return f"the merged record no longer says to leave them alone ({quiet[0]}): mark it by hand"
    links = sum(len(set(ids) - set(result.links.get(k, ())) - set(own))
                for k, ids in want.links.items() if LABELLED not in k)  # fmt: skip
    lost = sum(1 for n, v in want.values.items() if editable.get(n) and (
        n not in result.values or (strict and n not in part["decides"] and result.values[n] != v)))  # fmt: skip
    return f"{lost} field(s) and {links} link(s) are not as expected on the merged record" if lost or links else None


def untouched(sources: Sequence[Snapshot], now: Snapshot, part: Mapping[str, Any], now_id: NowId) -> bool:
    """Whether a merged record is just what its merge made: nothing gone, and nothing a person has put there since. Only
    then is it what the approver saw, so that the rest of its group may go into it."""
    sources, now = [followed(s, now_id) for s in sources], followed(now, now_id)
    want = sources[0]
    for s in sources[1:]:
        want, _ = expected(want, s, part["editable"], part["rules"])
    loose = {n: ok and n not in part["decides"] for n, ok in part["editable"].items()}
    own = {k: ids for k, ids in now.links.items() if LABELLED in k}  # a CRM drops a label, or gives one, by itself
    return not changed(Snapshot(want.values, {k: v for k, v in want.links.items() if LABELLED not in k} | own), now,
                       loose)  # fmt: skip


def apply(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, *, client: Client,
          once: Callable[[int], Client], folder: Path, who: str, few: int | None = None, pace: Pace | None = None,
          tell: Callable[[int, int], None] = lambda n, of: None) -> Outcome:  # fmt: skip
    """Carry out a stored plan, or go on with one that stopped. `client` carries the person's yes to the corrections,
    and `once(n)` to that many merges; it never retries, because a merge whose answer was lost must not be sent again.
    `few` is how many merges they said yes to when that is not all. `tell` hears which merge of how many is next."""
    pace = pace or Pace()

    def stopped(why: str) -> Outcome:  # by its first reads, before anything was sent
        _finish(conn, tenant, run_id, "stopped")
        return Outcome(run_id, "stopped", *_so_far(conn, tenant, run_id), reason=why)

    r, _, todo = check_apply(conn, tenant, adapter, run_id, folder)
    before, data = load(folder)
    begun = r["status"] != "previewed"
    some = todo if few is None else a_few(todo, before, few)
    with conn:
        conn.execute("UPDATE crm_cleanups SET status = 'applying' WHERE tenant = ? AND run_id = ?", (tenant, run_id))
        ig.log_event(conn, tenant, wb.provider_name(adapter.crm), "cleanup approved",
                     f"{run_id}: {len(some)} of {len(todo)} merges, by {who}")  # fmt: skip
    try:
        sights = {obj: pace.read(partial(_same_sight, MERGERS[adapter.crm], client, obj, data, some))
                  for obj in dict.fromkeys(m["object"] for m in some)}  # fmt: skip
        if begun:
            settings = wb.connection(conn, tenant, adapter.crm).settings
            if pace.read(lambda: adapter.account(client, settings)) != r["account"]:
                raise wb.WritebackError(f"run {run_id} was planned on another {adapter.crm} account than this "
                                        "connection reaches")  # fmt: skip
            fixed = wb.Applied(run_id, "applied", _so_far(conn, tenant, run_id)[0])
        else:
            fixed = wb.apply(conn, tenant, adapter, run_id, client=client, who=who, cleanup=True,
                             hours=GO_ON_DAYS * 24)  # fmt: skip
        ours = pace.read(partial(_ours, conn, tenant, adapter, run_id, client))
    except CallFailed as err:
        return stopped(f"the CRM could not be read ({wb.error_code(err)})")
    except wb.WritebackError as err:
        for m in todo if isinstance(err, _NewSight) else ():
            _set(conn, m, "skipped_changed", "what the connection may see or edit changed")
        return stopped(str(err))
    done = Outcome(run_id, "applied", fixed.counts)
    if fixed.status != "applied" or fixed.counts.get("failed") or fixed.counts.get("sending"):
        done.reason = fixed.reason or "a correction was not written"
    elif some:
        done.reason = _Merging(conn, tenant, adapter, run_id, before, data, client, once, folder, sights, ours,
                               pace, tell).all(some)  # fmt: skip
    done.merges = _so_far(conn, tenant, run_id)[1]
    if done.reason:
        done.status = "stopped"
    elif done.merges["planned"]:
        done.status = "tried"
    _finish(conn, tenant, run_id, "applied" if done.status == "applied" else "stopped")
    with conn:
        ig.log_event(conn, tenant, wb.provider_name(adapter.crm), f"cleanup {done.status}",
                     f"{run_id}: {fixed.counts.get('written', 0)} corrected, "
                     f"{done.merges['merged']} merged")  # fmt: skip
    return done


def _so_far(conn: sqlite3.Connection, tenant: str, run_id: str) -> tuple[Counter[str], Counter[str]]:
    """A run's corrections and merges by status, from the journal."""
    return (Counter(map(status, wb.rows(conn, tenant, run_id, *wb.STATUSES))),
            Counter(m["status"] for m in merges(conn, tenant, run_id)))  # fmt: skip


def _ours(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, client: Client) -> Ours:
    """What this run wrote, by record and field: only while it still says that is it no change by a person."""
    written = wb.rows(conn, tenant, run_id, "written")
    fields = {obj: adapter.schema(client, obj, sorted({x["field"] for x in written if x["object"] == obj}))
              for obj in dict.fromkeys(x["object"] for x in written)}  # fmt: skip
    out: Ours = defaultdict(dict)
    for x in written:
        if f := fields[x["object"]].get(x["field"]):  # out of sight since: then nothing says it is still ours
            out[x["object"], x["record_id"]][x["field"]] = x["after"], f
    return out


def a_few(todo: Sequence[dict[str, Any]], found: Mapping[str, Mapping[str, Snapshot]],
          n: int) -> list[dict[str, Any]]:  # fmt: skip
    """`n` merges to try first: some of each kind, so a person sees one of each in their CRM. A person or deal is only
    tried while no record of an earlier kind that it is linked to waits for a merge of its own: those come first, as in
    the whole run. So do the earlier merges of its own group: the journal is read in that order."""
    order = list(RECORD)
    waits = {(m["object"], i) for m in todo for i in (m["keep_id"], m["merge_id"])}

    def free(m: Mapping[str, Any]) -> bool:
        held = list[bool]()

        def look(obj: str, i: str) -> str:
            held.append(any((o, i) in waits for o in order[:order.index(m["object"])] if obj in ("", o)))
            return i

        for i in (m["keep_id"], m["merge_id"]):
            followed(found[m["object"]][i], look)
        return not any(held)

    held_up = {(m["object"], m["keep_id"]): m["merge_id"] for m in reversed(todo) if not free(m)}  # its group's first
    kinds: list[list[dict[str, Any]]] = [[] for _ in order]
    shut = set[tuple[str, str]]()
    for m in todo:
        group = m["object"], m["keep_id"]
        shut |= {group} if held_up.get(group) == m["merge_id"] else set()
        if group not in shut:
            kinds[order.index(m["object"])].append(m)
    turns = [m for turn in zip_longest(*kinds) for m in turn if m is not None]
    picked = {(m["object"], m["merge_id"]) for m in turns[:n]}
    return [m for m in todo if (m["object"], m["merge_id"]) in picked]


class _NewSight(wb.WritebackError):
    """The saved files no longer show all there is, so only a new plan helps."""


def _same_sight(merger: Merger, client: Client, obj: str, data: Mapping[str, Any],
                todo: Sequence[Mapping[str, Any]]) -> _Sight:  # fmt: skip
    """What we see of one kind of record, once we know it is still what the files were made with: a field or a kind of
    link that came into sight since is in no file, and a merge could drop it."""
    sight = _Sight(merger, client, obj, [Pair(m["keep_id"], m["merge_id"]) for m in todo if m["object"] == obj])
    if any(data["parts"][obj][k] != v for k, v in sight.part().items()):
        raise _NewSight("what this connection may see or edit in the CRM changed after the before file was "
                                "saved, so nothing was sent: plan the cleanup again")  # fmt: skip
    return sight


@dataclass
class _Merging:
    """The merges of one run, made one at a time."""

    conn: sqlite3.Connection
    tenant: str
    adapter: wb.Adapter
    run_id: str
    state: dict[str, dict[str, Snapshot]]  # each record as it was when last read: at the plan, or after its merge
    data: Mapping[str, Any]
    client: Client
    once: Callable[[int], Client]
    folder: Path
    sights: Mapping[str, _Sight]
    ours: Ours
    pace: Pace
    tell: Callable[[int, int], None]

    def __post_init__(self) -> None:
        self.merger = MERGERS[self.adapter.crm]
        self.pairs = {(p.object, p.merge): p for p in (Pair(**p) for p in self.data["merges"])}
        self.now_id = now_ids(self.conn, self.tenant, self.adapter.crm)
        self.done = {(m["object"], m["merge_id"]) for m in merges(self.conn, self.tenant, self.run_id)
                     if m["status"] == "merged"}  # fmt: skip
        self.planned = {obj: dict(some) for obj, some in self.state.items()}  # as the person was asked of them
        self.merged: set[str] = set()  # the records our merges left, by the id each has now
        for obj, i, s in _merged_before(self.folder):
            self.state[obj][i] = s
            self.merged.add(i)

    def still_ours(self, obj: str, i: str, now: Snapshot) -> set[str]:
        """The fields of a record that hold what this run wrote there."""
        some = {_spelled(n, self.sights[obj].editable): x for n, x in self.ours.get((obj, i), {}).items()}
        # A field that holds a time as well gets one from the CRM when a day is written to it.
        return {n for n, (after, f) in some.items()
                if after and (wb.canonical(now.values.get(n), f) or "").removesuffix("T00:00:00Z") == after}

    def all(self, todo: Sequence[dict[str, Any]]) -> str:
        """Merge each pair in turn. Returns why it stopped, or "" when it reached the end."""
        send, refused, full_for, tries = self.once(len(todo)), 0, 0.0, 0
        rest = list(reversed(todo))
        while rest:
            m = rest[-1]
            self.tell(len(todo) - len(rest) + 1, len(todo))
            try:
                self.pace.ready()
            except CallFailed as err:
                return f"the CRM could not be read ({wb.error_code(err)})"
            if not ig.get(self.conn, self.tenant, wb.provider_name(self.adapter.crm)).enabled:  # the kill switch
                return "write-back was turned off during the run"
            try:
                why = self.one(m, send)
            except CallFailed as err:  # turned away before it was looked at: this pair is asked for again
                if self.pace.meter is None or full_for >= GIVE_UP:
                    return "the CRM is taking no more calls for now, so the rest was not merged: go on with it later"
                full_for, tries = full_for + self.pace.wait(err, tries), tries + 1
                send = self.once(len(rest))  # a yes is for one call, and the CRM turned that one away
                continue
            if why:
                return why
            rest.pop()
            full_for, tries = 0.0, 0
            refused = refused + 1 if m["status"] == "failed" else 0
            if refused == IN_A_ROW:
                return f"the CRM refused {IN_A_ROW} merges in a row ({m['detail']})"
        return ""

    def set(self, m: dict[str, Any], status: str, detail: str | None = None, result: str | None = None) -> None:
        _set(self.conn, m, status, detail, result)

    def one(self, m: dict[str, Any], send: Client) -> str:
        """Merge one pair, or skip it. Returns why the run has to stop, if it does. Raises `CallFailed` when the CRM
        turned the merge away unseen because it is full."""
        obj, gone, sight = m["object"], m["merge_id"], self.sights[m["object"]]
        keep, state, part = self.now_id(obj, m["keep_id"]), self.state[obj], self.data["parts"][obj]
        pair = self.pairs[obj, gone]
        if pair.via and (obj, pair.via) not in self.done:
            self.set(m, "skipped_changed", f"it was to go with record {pair.via}, which was not merged")
            return ""
        try:
            found = self.pace.read(partial(self.merger.snapshot, self.client, obj, [keep, gone], sorted(sight.editable),
                                           sight.more))  # fmt: skip
        except (CallFailed, wb.WritebackError) as err:
            return f"a record could not be read before its merge ({_why(err)}): it was not merged"
        if any(i not in found or i not in state
               or changed(followed(state[i], self.now_id), followed(found[i], self.now_id), sight.editable,
                          self.still_ours(obj, i, found[i]), self.merged) for i in (keep, gone)):  # fmt: skip
            self.set(m, "skipped_changed", "a record changed after the before file was saved")
            return ""
        # A value no person can edit can still have come since, and a company merge may have been skipped.
        first = self.as_asked(obj, pair, found[keep])
        if why := sight.why_not(found[keep], found[gone]) or sight.no_longer(
                pair.asked, followed(first, self.now_id), followed(found[gone], self.now_id)):  # fmt: skip
            self.set(m, "skipped_changed", why)
            return ""
        _append(self.folder / LAST_LOOK, {"object": obj, "keep": keep, "merge": gone,
                                          "records": {i: asdict(found[i]) for i in (keep, gone)}})  # fmt: skip
        self.set(m, "sending")
        try:
            result = self.merger.merge(send, obj, keep, gone, _only_in(found[gone], found[keep], part))
        except guard.GuardRefused as err:
            self.set(m, "failed", err.result.rule_id)
            return "not approved by a person"
        except (CallFailed, wb.Unknown) as err:
            code = wb.error_code(err) if isinstance(err, CallFailed) else "an unreadable answer"
            if isinstance(err, CallFailed):
                if full(err):
                    self.set(m, "planned")
                    raise
                if err.status == 401:
                    self.set(m, "planned")
                    return "the CRM no longer takes this key, so the rest was not merged"
                if err.status not in (0, 408) and err.status < 500:
                    self.set(m, "failed", code)
                    return ""
            if (landed := self.settled(m, code)) is None:
                return ("" if m["status"] == "failed" else
                        f"the CRM did not answer a merge ({code}): whether it landed is unknown")  # fmt: skip
            result = landed
        self.set(m, "merged_check", NOT_READ, result)  # "merged" only once it is read back whole
        for i in (keep, gone):
            self.now_id.moved(obj, i, result)
        why, now = _verify(self.merger, self.client, obj, [found[keep], found[gone]], result, part, self.now_id,
                           self.pace)  # fmt: skip
        if now is None or why is not None:
            self.set(m, "merged_check", why)
            return f"two {PLURAL[obj]} were merged, but {why}"
        _append(self.folder / MERGED, {"object": obj, "id": result, "record": asdict(now)})
        self.set(m, "merged")
        state[result] = now
        self.merged.add(result)
        self.done.add((obj, gone))
        self.ours.pop((obj, keep), None)
        return ""

    def as_asked(self, obj: str, p: Pair, now: Snapshot) -> Snapshot:
        """The record the person said yes to. One that our own merge has since added to is judged as it was before: a
        phone number that came with an earlier copy is no reason to doubt the next one. `changed` has already made
        sure that nobody else touched it."""
        if p.via:
            return self.planned[obj][p.via]
        return self.planned[obj][p.keep] if self.now_id(obj, p.keep) in self.merged else now

    def settled(self, m: dict[str, Any], code: str) -> str | None:
        """What became of a merge whose answer was lost, once it can't be on its way any more: the id of the merged
        record, or None, with the pair marked as failed when it never landed."""
        if self.pace.meter is None:
            return None
        self.pace.tell(f"The CRM did not answer a merge ({code}). Waiting {wb.SETTLE_MINUTES} minutes, then looking "
                       "whether it was made")  # fmt: skip
        self.pace.sleep(wb.SETTLE_MINUTES * 60 + 30)
        self.pace.tell("")
        try:
            return self.pace.read(lambda: _landed(self.conn, self.merger, self.client, m, True))
        except (CallFailed, wb.WritebackError):
            return None


def _landed(conn: sqlite3.Connection, merger: Merger, client: Client, m: dict[str, Any], old: bool) -> str | None:
    """The id of the record a merge with a lost answer left, if it landed. `old`: it can't be on its way any more, so if
    the two are still apart it never landed. A record that is gone altogether stays unknown."""
    result, kept = (merger.now_at(client, m["object"], m[k]) for k in ("merge_id", "keep_id"))
    if result is None or result == m["merge_id"] or result != kept:  # still apart, whatever anyone else merged since
        if result is not None and old:
            _set(conn, m, "failed", "never landed" if result == m["merge_id"] else
                 f"never landed: someone else merged the record into {result}")  # fmt: skip
        return None
    return result


def _append(path: Path, line: Mapping[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")
        to_disk(f)


def _merged_before(folder: Path) -> Iterable[tuple[str, str, Snapshot]]:
    """The merged records an earlier part of this run left, as they were read back."""
    path = folder / MERGED
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else ():
        try:
            x = json.loads(line)
            yield x["object"], x["id"], _whole(x["record"])
        except (ValueError, KeyError, TypeError, AttributeError):  # cut off by a crash: then its group is left alone
            continue


def _whole(r: Mapping[str, Any]) -> Snapshot:
    return Snapshot(r["values"], {k: tuple(v) for k, v in r["links"].items()})  # JSON has no tuples


def _only_in(s: Snapshot, other: Snapshot, part: Mapping[str, Any]) -> dict[str, str]:
    editable, apart = part["editable"], _apart(other, s, part["rules"])
    noes = {n: v for n, v in _noes(s, part["rules"]).items() if editable.get(n) and other.values.get(n) != v}
    return {n: v for n, v in s.values.items() if editable.get(n) and n not in other.values and n not in apart} | noes


def _why(err: CallFailed | wb.WritebackError) -> str:
    return wb.error_code(err) if isinstance(err, CallFailed) else str(err)


def _verify(merger: Merger, client: Client, obj: str, sources: Sequence[Snapshot], result: str,
            part: Mapping[str, Any], now_id: NowId, pace: Pace, *,
            strict: bool = True) -> tuple[str | None, Snapshot | None]:  # fmt: skip
    """Read a merged record back until it holds what both records held, or the waits run out."""
    why: str | None = None
    now: Snapshot | None = None
    for wait in (0.0, *WAITS):
        if wait:
            pace.sleep(wait)
        try:
            now = pace.read(partial(merger.snapshot, client, obj, [result], sorted(part["editable"]),
                                    part["links_read"])).get(result)  # fmt: skip
        except (CallFailed, wb.WritebackError) as err:
            why = f"the result could not be read ({_why(err)})"
            continue
        why = missing([followed(s, now_id) for s in sources], now and followed(now, now_id), part,
                      [now_id(obj, result)], strict=strict)  # fmt: skip
        if why is None:
            break
    return why, now


# --- afterwards ----------------------------------------------------------------------------------------------------


def check(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, *, client: Client,
          folder: Path, pace: Pace | None = None, now: datetime | None = None) -> Outcome:  # fmt: skip
    """Settle the changes a run left unsettled by reading the CRM. Sends nothing."""
    pace, now = pace or Pace(), now or datetime.now(UTC)
    c = _cleanup(conn, tenant, run_id)
    if c["status"] == "planned":
        raise wb.WritebackError(f"run {run_id} was not applied, so there is nothing to check")
    if adapter.account(client, wb.connection(conn, tenant, adapter.crm, undo=True).settings) != wb.run(
            conn, tenant, run_id)["account"]:  # fmt: skip
        raise wb.WritebackError(f"run {run_id} changed another {adapter.crm} account than this connection reaches")
    _, data = load(folder)
    looks, all_of = _last_looks(folder), merges(conn, tenant, run_id)
    for m in all_of:
        if m["status"] == "sending" and (result := _landed(
                conn, MERGERS[adapter.crm], client, m, wb.settled(m["at"], now))):  # fmt: skip
            _set(conn, m, "merged_check", NOT_READ, result)
        if m["status"] == "merged_check":
            why: str | None = f"{LAST_LOOK} can't be read, so compare the two by hand"
            if (look := looks.get((m["object"], m["merge_id"]))) is not None:
                why, found = _verify(MERGERS[adapter.crm], client, m["object"], look, m["result_id"],
                                     data["parts"][m["object"]], now_ids(conn, tenant, adapter.crm), pace,
                                     strict=False)  # fmt: skip
                if found is not None and untouched(look, found, data["parts"][m["object"]], now_ids(
                        conn, tenant, adapter.crm)):  # fmt: skip
                    _append(folder / MERGED, {"object": m["object"], "id": m["result_id"], "record": asdict(found)})
            _set(conn, m, "merged" if why is None else "merged_check", why)
    wb.settle(conn, tenant, adapter, run_id, client=client, now=now)
    fixes = _so_far(conn, tenant, run_id)[0]
    if not any(fixes[s] for s in ("planned", "sending", "failed")) and wb.run(
            conn, tenant, run_id)["status"] in ("applying", "stopped"):  # fmt: skip
        with conn:  # cut off, but every correction turns out to be written: the merges can go on
            conn.execute("UPDATE crm_write_runs SET status = 'applied' WHERE tenant = ? AND run_id = ?",
                         (tenant, run_id))  # fmt: skip
    out = Outcome(run_id, c["status"], fixes, Counter(m["status"] for m in all_of))
    if c["status"] == "applying":  # its process died part way
        out.status = "stopped"
        _finish(conn, tenant, run_id, "stopped")
    return out


def _last_looks(folder: Path) -> dict[tuple[str, str], list[Snapshot]]:
    """Both records as they were read just before each merge was sent, by the kind and the id merged away. That is
    what the merged record is held to: after an earlier merge the kept record holds more than the before file shows."""
    out: dict[tuple[str, str], list[Snapshot]] = {}
    path = folder / LAST_LOOK
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if path.is_file() else ():
        try:
            x = json.loads(line)
            out[x.get("object", "accounts"), x["merge"]] = [
                Snapshot(**x["records"][i]) for i in (x["keep"], x["merge"])]  # fmt: skip
        except (ValueError, KeyError, TypeError):  # cut off by a crash, before its merge was sent
            continue
    return out


def save_result(conn: sqlite3.Connection, tenant: str, adapter: wb.Adapter, run_id: str, *, client: Client,
                folder: Path) -> None:  # fmt: skip
    """`result.csv`: what happened to each approved change. `after-live.csv`: the changed records as the CRM holds
    them now. The first is written from the journal alone, so it is saved even when the CRM can't be read."""
    fixes, pairs = wb.rows(conn, tenant, run_id, *wb.STATUSES), merges(conn, tenant, run_id)
    before, data = load(folder)
    names = names_in(data)
    review_lists.save(folder / RESULT_CSV, RESULT_HEADER, [
        *(("correct", RECORD[r["object"]], r["record_id"], names[r["object"], r["record_id"]], r["field"],
           r["before"] or "", r["after"] or "", "", "", outcome(r), r["detail"] or "") for r in fixes),
        *(("merge", RECORD[m["object"]], m["keep_id"], _both(before.get(m["object"], {}), m), "", "", "",
           m["merge_id"], m["result_id"] or "",
           OUTCOMES[m["status"]], m["detail"] or "") for m in pairs)])  # fmt: skip
    rows: list[tuple[object, ...]] = []
    for obj, part in data["parts"].items():
        if results := list(dict.fromkeys(m["result_id"] for m in pairs if m["object"] == obj and m["result_id"])):
            found = read_all(MERGERS[adapter.crm], client, obj, results, sorted(part["editable"]), part["links_read"],
                             Pace())  # fmt: skip
            rows += _lines((obj, i, found[i]) for i in results if i in found)
    for obj in wb.OBJECTS:
        mine = [r for r in fixes if r["object"] == obj and r["status"] in ("written", "sending")]
        for i in range(0, len(mine), adapter.batch):
            some = mine[i:i + adapter.batch]
            now = adapter.read(client, obj, sorted({r["record_id"] for r in some}), sorted({r["field"] for r in some}))
            rows += [_line(r, wb.shown(now[r["record_id"]].get(r["field"])), names)
                     for r in some if r["record_id"] in now]  # fmt: skip
    review_lists.save(folder / LIVE_CSV, SAVED_HEADER, rows)


def _both(before: Mapping[str, Snapshot], m: Mapping[str, Any]) -> str:
    sides = [title(before[i], m["object"]) for i in (m["merge_id"], m["keep_id"]) if i in before]
    return " into ".join(sides)


# How each journal status reads to the person who approved it.
OUTCOMES = {
    "planned": "not reached", "sending": "unknown", "written": "changed", "failed": "failed",
    "skipped_changed": "skipped, changed since approval", "undone": "put back", "declined": "not approved",
    "blocked": "not tried", "merged": "merged", "merged_check": "merged, needs a look",
}  # fmt: skip
