"""The monthly cleanup as plain functions, for the command (`cli/crm_cleanup.py`) and any page put on top of it.

    with desk.opened("acme", "hubspot", db=..., out=...) as d:
        d.make_lists()                                   # what could be cleaned; the CRM is only read
        d.answer({p.id: worklist.Answer("yes") for p in d.proposals() if ...})
        plan = d.plan()                                  # saves the before and after files; the CRM is only read
        c = d.confirmation(plan.run_id)                  # what the approver must read, and what they must type
        d.apply(plan.run_id, name=..., phrase=..., digest=c.digest, user=...)
    desk.progress(db, "acme", plan.run_id)               # from any process, while it runs

Every refusal is a `crm_writeback.WritebackError`, whose message names no value from the CRM and is safe to show. A
caller must take `name` and `phrase` from what a person typed, never fill them in. Only one `opened` runs at a time
per business and CRM.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core import days
from gtm_stack.core.client import CallFailed, Client, Monitor, Transport, UrllibTransport
from gtm_stack.crm import salesforce as sf_reader
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import cleanup, hubspot, review, salesforce, tidy, twins, worklist  # noqa: F401 (registers both)
from gtm_stack.crm_writeback.pace import Meter, Pace
from gtm_stack.data import warehouse
from gtm_stack.quality import dedupe, review_lists

KIND = "cleanup"  # what its requests to a manager are filed under
REQUEST = "merge-request.html"  # the page the manager opens
CALLED = {"hubspot": "HubSpot", "salesforce": "Salesforce"}
TRY = 10  # the merges we suggest to make first, and look at in the CRM
LONG = 10 * 60.0  # a cleanup that takes longer than this says so
DOUBT = " CHECK FIRST: "  # what the line of a doubtful merge has in it
PLANNED = "merges-planned.csv"
PLANNED_HEADER = ("record", "merged_away", "its_id", "into", "id_that_stays", "check_first", "values_left_out")
KEYS = {"accounts": "account_id", "contacts": "contact_id", "opportunities": "opp_id"}


@dataclass(frozen=True)
class Confirmation:
    """The last question: what will change, what is permanent, and what a person types to go ahead."""

    run_id: str
    account: str  # the CRM account it changes
    approver: str  # the manager who approved it, whom the business named
    phrase: str  # typed exactly
    corrections: Sequence[Mapping[str, Any]]  # object, record_id, name, field, before, after
    merges: Sequence[str]  # one line per pair, every one of them
    before: Path
    after: Path
    warning: Sequence[str]
    digest: str  # of all the above and the saved files: `apply` refuses when it no longer matches
    pairs: Mapping[str, int] = field(default_factory=dict)  # how many of `merges` are of each kind of record
    trial: str = ""  # typed instead of `phrase` to merge a few first; the number in it may be any smaller one
    reviewed: bool = False  # `approver` has said yes to it already, on a page of their own
    listed: Path | None = None  # every merge on a line of its own, for a spreadsheet

    def check_name(self, typed: str) -> None:
        review.full_name(typed)

    def check_phrase(self, typed: str) -> int | None:
        """How many merges the typed words say yes to, when that is not all of them."""
        said = re.fullmatch(r"TRY ([1-9]\d{0,8})(.*)", typed.strip())
        if self.trial and said and self.trial.endswith(f" {TRY}{said[2]}") and int(said[1]) < len(self.merges):
            return int(said[1])
        if typed.strip() != self.phrase:
            raise wb.WritebackError(f"not confirmed; nothing changed (the plan can be applied for {cleanup.GO_ON_DAYS} "
                                    "days)")  # fmt: skip
        return None


@dataclass
class Desk:
    """One business's cleanup of one CRM, open for work. Made by `opened`."""

    tenant: str
    crm: str
    out: Path
    folder: Path
    conn: sqlite3.Connection
    connection: ig.Connection
    client: Client
    approved: Callable[..., Client]  # (operations, calls) -> a client that may make that many of them
    pace: Pace  # waits for the CRM; set its `tell` to hear why
    audit: guard.ListAudit
    touched: list[str] = field(default_factory=list)

    @property
    def adapter(self) -> wb.Adapter:
        return wb.ADAPTERS[self.crm]

    @property
    def merge_seconds(self) -> float:
        return cleanup.MERGERS[self.crm].merge_seconds

    def run_folder(self, run_id: str) -> Path:
        if not wb.RUN_ID.fullmatch(run_id):  # it names a folder
            raise wb.WritebackError("a run id looks like 20261219T120000Z-1a2b3c")
        self.touched.append(run_id)
        return self.folder / "runs" / run_id

    # --- the lists ---

    def make_lists(self) -> tuple[int, int]:
        """Work out what could be cleaned from the last sync. Returns how many merges and fields there are."""
        tables = self._tables()
        wb.connection(self.conn, self.tenant, self.crm)
        people = tables["accounts"], tables["contacts"], tables["opportunities"]
        found = review_lists.duplicates(*people)
        merges = worklist.companies(review_lists.merge_rows(*people, found))
        # A record that may be merged away is not worth correcting first, unless someone said it is no duplicate.
        declined = worklist.said_no(self.folder, cleanup.last_declined(self.conn, self.tenant, self.crm))
        one = {_bare(m.duplicate_id): _bare(m.survivor_id) for m in found.matches
               if ("accounts", frozenset(map(_bare, (m.survivor_id, m.duplicate_id)))) not in declined}  # fmt: skip
        going = {("accounts", i): keep for i, keep in one.items()}
        names = {str(a["account_id"]).split(":", 1)[-1]: str(a["name"] or "") for a in tables["accounts"]}
        for obj, same in self._twins(tables, one, names, declined).items():
            merges += worklist.twin_rows(obj, same, self.crm)
            going |= {(obj, t.merge.id): t.keep.id for t in same
                      if (obj, frozenset((t.keep.id, t.merge.id))) not in declined}  # fmt: skip
        fixes: list[tuple[object, ...]] = []
        seen: dict[str, dict[str, Any]] = {}
        asked: list[tuple[Any, ...]] = []
        numbers = wb.phones(self.connection.settings, self.crm)
        cleaned = wb.cleaned(self.connection.settings, self.crm)
        # What a company and its people say about each other is read too, where a listed field can use it.
        helped = {obj for obj, some in cleaned.items() if {tidy.role(obj, n) for n in some} & tidy.HELPED}
        for obj, listed in cleaned.items():
            fields = self.adapter.schema(self.client, obj, listed)
            wb.check_schema(fields, listed, obj, numbers=numbers.get(obj, ()))
            # GTM Stack's own number, never a person's to type.
            fields.pop(self.connection.settings.get("score_field", ""), None)
            rids = sorted(rid for r in tables[obj] if (obj, rid := _bare(r[KEYS[obj]])) not in going)
            rids = [r for r in rids if self.adapter.valid_id(r)]
            into = {r: keep for (kind, r), keep in going.items() if kind == obj and self.adapter.valid_id(r)}
            more = self._look(obj) if fields and helped and obj in tidy.LOOK[self.crm] else []
            own = {n.lower() for n in fields}  # Salesforce takes any mix of capitals, and no field twice
            read = self._read(obj, [*rids, *sorted(into)], [*fields, *(n for n in more if n.lower() not in own)])
            if fields and helped:
                seen[obj] = read
            current = {r: read[r] for r in rids if r in read}
            twin: dict[str, list[tuple[str, Any]]] = defaultdict(list)
            for r in sorted(into):
                twin[into[r]].append((r, read.get(r, {})))
            whose = names if obj == "accounts" else {
                str(r[KEYS[obj]]).split(":", 1)[-1]: f"at {names.get(str(r['account_id']).split(':', 1)[-1], '')}"
                for r in tables[obj]}  # fmt: skip
            asked.append((obj, fields, current, whose, twin))
        for obj, fields, current, whose, twin in asked:
            near = self._near(obj, fields, current, tables, going, seen) if obj in helped else {}
            fixes += worklist.fix_rows(obj, fields, current, whose, self.crm, twin, near)
        worklist.save(self.folder, merges, fixes, declined, self._left_out())
        return len(merges), len(fixes)

    def _read(self, obj: str, rids: Sequence[str], names: Sequence[str]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for i in range(0, len(rids) if names else 0, self.adapter.batch):
            out |= self.adapter.read(self.client, obj, rids[i:i + self.adapter.batch], names)
        return out

    def _look(self, obj: str) -> list[str]:
        """The fields that say something about other records too, as far as the CRM has them and lets us see them."""
        try:
            return list(self.adapter.schema(self.client, obj, tidy.LOOK[self.crm][obj]))
        except CallFailed as err:
            if err.status != 403:
                raise
            return []  # then there is less to go by, and more is left for a person to type

    def _near(self, obj: str, fields: Mapping[str, wb.Field], rows: Mapping[str, Mapping[str, Any]],
              tables: Mapping[str, Sequence[Mapping[str, Any]]], going: Mapping[tuple[str, str], str],
              seen: dict[str, dict[str, Any]]) -> dict[str, tidy.Near]:  # fmt: skip
        """What the CRM says elsewhere about the records that have a question. The other kind of record is read for just
        those, unless it was read already (`seen`)."""
        open_ = tidy.unsettled(obj, fields, rows)
        own = {rid: tidy.by_role(obj, rows[rid]) for rid in open_}

        def ends(i: str) -> str:
            return going.get(("accounts", i), i)

        def others(kind: str, ids: set[str]) -> dict[str, dict[str, str]]:
            if kind not in seen:
                ids = {i for i in ids if self.adapter.valid_id(i)}
                seen[kind] = self._read(kind, sorted(ids), self._look(kind) if ids else [])
            return {i: tidy.by_role(kind, seen[kind][i]) for i in ids if i in seen[kind]}

        now_at = {i: _bare(c["account_id"] or "") for c in tables["contacts"]
                  if ("contacts", i := _bare(c["contact_id"])) not in going}  # fmt: skip
        at = {i: ends(company) for i, company in now_at.items()}
        if obj == "accounts":
            theirs = others("contacts", {i for i, company in at.items() if company in own})
            people: dict[str, list[dict[str, str]]] = defaultdict(list)
            for i in sorted(theirs):
                people[at[i]].append(theirs[i])
            taken = {dedupe.base_domain(a["domain"]) for a in tables["accounts"]}
            return {rid: tidy.of_people(x, people[rid], taken) for rid, x in own.items()}
        known = {_bare(a["account_id"]): {"name": str(a["name"] or ""), "country": str(a["region"] or "")}
                 for a in tables["accounts"]}  # fmt: skip
        gaps = {at[rid] for rid in own if any(tidy.role(obj, n) in tidy.PLACES and rows[rid].get(n) in (None, "")
                                              for n in fields)}  # fmt: skip
        places = others("accounts", gaps & known.keys())
        also = {rid: known.get(now_at[rid], {}).get("country", "") for rid in own}
        return {rid: tidy.of_company(x, {**known.get(at[rid], {}), **places.get(at[rid], {})}, also[rid])
                for rid, x in own.items()}  # fmt: skip

    def _left_out(self) -> list[str]:
        """What the lists can't cover because the CRM's user may not see it. Only Salesforce is read with parts missing:
        elsewhere that stops the sync."""
        looked_for = self.merge_records if wb.max_merges(self.connection.settings) else ()
        if self.crm != salesforce.NAME or not {"contacts", "leads"} & set(looked_for):
            return []
        gaps = self._not_read()
        then = "then sync with --mode full and list again (runbook section 1)"
        if gaps is None:
            return ["We can't tell whether every contact and lead was read: sync with --mode full and list again"]
        out = []
        for obj, fields in gaps.items():
            hidden = [f for f in fields if f in sf_reader.ASKED]
            if obj in looked_for and not fields:
                out.append(f"The {obj} were NOT looked at, so duplicates among them are missing here: Salesforce "
                           f"doesn't let the sync's user read them. Allow that, {then}")  # fmt: skip
            elif obj in looked_for and hidden:
                out.append(f"No {obj} can be merged yet: Salesforce hides {listed(hidden)}, so we can't see who asked "
                           f"to be left alone. Let the user see them, {then}")  # fmt: skip
        return out

    def _twins(self, tables: Mapping[str, Sequence[Mapping[str, Any]]], one: Mapping[str, str],
               names: Mapping[str, str],
               declined: Collection[tuple[str, frozenset[str]]]) -> dict[str, list[twins.Twin]]:  # fmt: skip
        """The people and deals that look like one, by kind, once merging is on. `one` is each company on this month's
        list by the one it would go into."""

        def at(i: str) -> tuple[str, str]:
            i = _bare(i)
            return one.get(i, i), names.get(i, "")

        out = {}
        for obj in self.merge_records if wb.max_merges(self.connection.settings) else ():
            if obj != "accounts":
                company = {i: str(r["account_id"] or "") for r in (*tables["leads"], *tables.get(obj, ()))
                           if self._kind(r) == obj and self.adapter.valid_id(i := _bare(_id(r)))}  # fmt: skip
                ones = twins.read(self.adapter, self.client, obj, sorted(company), company, at)
                asked, no = (twins.deals if obj == "opportunities" else twins.people)(
                    ones, partial(_settled, declined, obj))
                out[obj] = [*asked, *(t for t, _ in no)]
        return out

    @property
    def merge_records(self) -> tuple[str, ...]:
        return wb.merge_records(self.connection.settings, self.adapter.merges)

    def _kind(self, row: Mapping[str, Any]) -> str:
        """What a row of the synced copy is in the CRM: its `leads` hold everyone, whichever kind they are."""
        if "opp_id" in row:
            return "opportunities"
        return "leads" if _bare(_id(row)).startswith(salesforce.LEAD) and self.crm == salesforce.NAME else "contacts"

    def _tables(self) -> dict[str, list[dict[str, Any]]]:
        path = self.out / "crm" / self.crm / "warehouse.db"
        if not path.is_file():
            raise wb.WritebackError(f"there is no synced copy of the CRM: run make crm-sync CRM={self.crm} first")
        conn = warehouse.connect(path)
        try:
            warehouse.migrate(conn)
            return {t: [r for r in warehouse.rows(conn, t) if r["deleted_in_crm_at"] is None] for t in (*KEYS, "leads")}
        finally:
            conn.close()

    def _not_read(self) -> dict[str, list[str]] | None:
        """What the last sync could not read (`crm.mark_read`), or None when the copy doesn't say."""
        conn = warehouse.connect(self.out / "crm" / self.crm / "warehouse.db")
        try:
            row = conn.execute("SELECT not_read FROM crm_reads WHERE crm = ?", (self.crm,)).fetchone()
        finally:
            conn.close()
        return dict(json.loads(row[0])) if row and row[0] else None

    def _company_names(self) -> dict[str, str]:
        try:
            return {_bare(a["account_id"]): str(a["name"] or "") for a in self._tables()["accounts"]}
        except wb.WritebackError:  # the synced copy is gone: a company is shown by its id
            return {}

    def proposals(self) -> list[worklist.Proposal]:
        return worklist.proposals(self.folder)

    def answer(self, answers: Mapping[str, worklist.Answer]) -> None:
        worklist.answer(self.folder, answers)

    # --- the plan and the last question ---

    def plan(self) -> cleanup.Plan:
        """Save every affected record as it is and as it would be. Nothing in the CRM changes."""
        yes, no, changes = worklist.read(self.folder, self.crm)
        # A list can be planned more than once: a pair merged since is one record now, and the rest follow the new id.
        now_id, own = cleanup.now_ids(self.conn, self.tenant, self.crm), f"{self.crm}:"
        yes, no = ([cleanup.Pair(keep, gone, p.keep_name, p.merge_name, p.suggestion, p.why, p.object) for p in some
                    if (keep := now_id(p.object, p.keep)) != (gone := now_id(p.object, p.merge))]
                   for some in (yes, no))  # fmt: skip
        no = list({(p.object, frozenset((p.keep, p.merge))): p for p in no}.values())  # two may have become one pair
        no += self._older_noes(yes, now_id)
        changes = [wb.Change(x.object, own + now_id(x.object, x.record_id.removeprefix(own)), x.field, x.value, x.was,
                             x.name, x.why, x.sure) for x in changes]  # fmt: skip
        made = cleanup.plan(self.conn, self.tenant, self.adapter, yes, no, changes, client=self.client,
                            runs=self.folder / "runs", pace=self.pace)  # fmt: skip
        self.touched.append(made.run_id)
        return made

    def _older_noes(self, yes: Sequence[cleanup.Pair], now_id: cleanup.NowId) -> list[cleanup.Pair]:
        """The noes of earlier months between two records that both have a yes now. The list may offer each of them
        with a third record only, and the yeses would then join the two."""
        listed = {(obj, frozenset(now_id(obj, _bare(i)) for i in (p.record_id, p.merge_record_id)))
                  for p in worklist.proposals(self.folder) if p.kind == "merge" for obj in [worklist.OBJECT[p.record]]}
        going = {(p.object, i) for p in yes for i in (p.keep, p.merge)}
        older = cleanup.last_declined(self.conn, self.tenant, self.crm) - listed
        both = sorted((obj, *sorted(pair)) for obj, pair in older
                      if len(pair) == 2 and {(obj, i) for i in pair} <= going)  # fmt: skip
        return [cleanup.Pair(a, b, object=obj) for obj, a, b in both]

    def seal(self, run_id: str) -> str:
        """What a manager's yes is tied to: the run, its corrections, and its before file, which names every merge, held
        to the last byte by `check_files`. So a yes covers a trial and the rest alike, and never another plan."""
        saved = cleanup.saved_files(self.conn, self.tenant, run_id)[cleanup.BEFORE]
        fixes = [[r[k] for k in ("object", "record_id", "field", "before", "after")]
                 for r in wb.rows(self.conn, self.tenant, run_id, *wb.STATUSES)]  # fmt: skip
        return hashlib.sha256(json.dumps([self.crm, run_id, saved, fixes]).encode()).hexdigest()

    def _lists(self) -> str:
        return review.lists_mark(self.folder / n for n in (worklist.MERGES, worklist.FIXES))

    def asked_about(self, run_id: str) -> review.Review | None:
        return review.last(self.conn, self.tenant, KIND, run_id=run_id)

    def ask(self, run_id: str, by: str) -> tuple[review.Review, Path]:
        """Write the page that asks the business's manager about a run, for `by` to send them. Nothing is sent."""
        run = self.run_folder(run_id)
        r, fixes, todo = cleanup.check_apply(self.conn, self.tenant, self.adapter, run_id, run)
        before, data = cleanup.load(run)
        going, lost = self._going(run_id, data, todo)
        names, at = cleanup.names_in(data), self._company_names()

        def side(p: cleanup.Pair, i: str) -> str:
            found = before[p.object]
            return f"{_named(found, i, p)} ({_about(found[i], p.object, i, at)})"

        items = [review.Item((p.object, p.merge), cleanup.RECORD[p.object], side(p, p.merge), side(p, p.keep),
                             _doubt(before[p.object], p), x) for p, x in zip(going, lost, strict=True)]  # fmt: skip
        told = {(x["object"], x["record_id"], x["field"]): x for x in data["corrections"]}
        for x in sorted(fixes, key=lambda x: (x["field"], x["object"])):
            ids = x["object"], x["record_id"], x["field"]
            why, sure = told[ids].get("why", ""), told[ids].get("sure", True)
            items.append(review.Item(ids, cleanup.RECORD[x["object"]], x["before"] or "", x["after"],
                                     "" if sure else f"This value was {why}.", field=x["field"],
                                     name=f"{names[ids[:2]] or '(no name)'} (id {x['record_id']})",
                                     why=why if sure else ""))  # fmt: skip
        asked = review.ask(
            self.conn, self.tenant, KIND, self.crm, run_id, seal=self.seal(run_id), lists=self._lists(),
            manager=cleanup.approver(self.connection.settings), asked_by=by, items=items,
            where=f"{CALLED[self.crm]} account {r['account']}", path=run / REQUEST)  # fmt: skip
        return asked, run / REQUEST

    def hear(self, run_id: str, pasted: str) -> review.Review:
        """Take the manager's answer. What they skipped is left out of the run, and asked again next month."""
        self.run_folder(run_id)
        with self.conn:
            r = review.hear(self.conn, self.tenant, KIND, run_id, pasted, seal=self.seal(run_id))
            if r.status == "approved":
                cleanup.skip(self.conn, self.tenant, run_id, self.run_folder(run_id), [r.items[i] for i in r.skipped],
                             f"{cleanup.SKIPPED}{r.manager}")  # fmt: skip
        return r

    def _going(self, run_id: str, data: Mapping[str, Any], todo: Sequence[Mapping[str, Any]]
               ) -> tuple[list[cleanup.Pair], list[list[tuple[str, str, str]]]]:  # fmt: skip
        """The merges still to make, each still a yes, with the values each one leaves out."""
        left = {(m["object"], m["merge_id"]) for m in todo}
        going = [p for p in (cleanup.Pair(**p) for p in data["merges"]) if (p.object, p.merge) in left]
        self._still_yes([(p.object, p.asked.keep, p.merge) for p in going])
        dropped = defaultdict(list)
        for x in self.after(run_id):
            if x["what"] == "field":
                dropped[x["record"], x["from_record_id"]].append(
                    (str(x["field"]), str(x["value_replaced"]), str(x["value_after"])))  # fmt: skip
        return going, [dropped[cleanup.RECORD[p.object], p.merge] for p in going]

    def confirmation(self, run_id: str) -> Confirmation:
        """What the person who starts it reads and types. Refused when the plan may not be applied now, or when the
        manager has not approved it as it is."""
        run = self.run_folder(run_id)
        r, fixes, todo = cleanup.check_apply(self.conn, self.tenant, self.adapter, run_id, run)
        yes = review.require(self.conn, self.tenant, KIND, run_id, seal=self.seal(run_id))
        who = yes.manager
        before, data = cleanup.load(run)
        going, lost = self._going(run_id, data, todo)
        names = cleanup.names_in(data)
        fixes = [{**x, "name": names[x["object"], x["record_id"]]} for x in fixes]
        at = self._company_names()
        merges = [_question(before[p.object], x, p, at) for p, x in zip(going, lost, strict=True)]
        rows = [(cleanup.RECORD[p.object], _named(before[p.object], p.merge, p), p.merge,
                 _named(before[p.object], p.keep, p), p.keep, p.why if p.suggestion == "check first" else "",
                 "; ".join(f"{name}: {gone} (stays {stays})" for name, gone, stays in x))
                for p, x in zip(going, lost, strict=True)]  # fmt: skip
        try:
            review_lists.save(run / PLANNED, PLANNED_HEADER, rows)
        except OSError:  # Windows, while a spreadsheet has it open
            raise wb.WritebackError(f"{PLANNED} could not be saved: close it if it is open, then try again") from None
        saved = run / cleanup.BEFORE_CSV
        warning = ["You are about to change your live CRM.",
                   f"{who} approved this on {days.stamped(yes.answered_at)}"
                   + (f", and skipped {yes.said(yes=False)}. Those are not made." if yes.skipped else ".")]
        pairs = Counter(m["object"] for m in todo)
        if todo:
            parts = data["parts"]
            warning += [
                f"{listed([f'{n} pair(s) of {cleanup.PLURAL[o]}' for o, n in pairs.items()])} become one record each. "
                f"MERGES ARE PERMANENT: {self.crm} can't separate them again, and neither can we.",
                "Where the two records disagree, your CRM keeps the value in the after file and drops the other for "
                "good. For some fields the CRM has its own rule or works the value out, and the after file says so.",
                "What is linked to either record moves to the one that stays. We read it back after each merge, and "
                "stop if anything we know of is missing.",
                *dict.fromkeys(x for o in pairs for x in cleanup.MERGERS[self.crm].also_lost[o])]  # fmt: skip
        if fixes:
            warning.append(f"{len(fixes)} field(s) are written over with the new value. These can be undone, except on "
                           "a record that is then merged.")  # fmt: skip
        warning.append(f"The old values stay saved in {saved}. Keep that file.")
        if todo:
            warning.append("For each record it holds every field, and the id of each record linked to it of the kinds "
                           "we know. A link of a kind we don't know is not in it. It doesn't hold the text of notes "
                           "and emails, and it can't undo a merge.")  # fmt: skip
            unread: dict[str, list[str]] = {}
            behind: set[str] = set()
            for o in pairs:
                own = {k for k in parts[o]["links_not_read"] if cleanup.MERGERS[self.crm].behind.fullmatch(k)}
                behind |= own
                if named := [k for k in parts[o]["links_not_read"] if k not in own]:
                    unread.setdefault(", ".join(named), []).append(cleanup.PLURAL[o])
            warning += [f"We don't read links from {listed(which)} to {kinds}, so the file doesn't list any, and we "
                        "can't tell whether they all move." for kinds, which in unread.items()]  # fmt: skip
            if behind:
                warning.append(f"Nor do we read {len(behind)} kind(s) of record {self.crm} keeps for itself, such as "
                               f"feeds and insights. {run / cleanup.BEFORE} names each one under links_not_read.")
        asked = len(data["merges"]) - self._skipped(run_id)
        if done := asked - len(todo):
            warning.append(f"This goes on with a cleanup that stopped: {done} of its {asked} merges were "
                           "made or skipped before.")  # fmt: skip
        seconds = len(todo) * cleanup.MERGERS[self.crm].usual_seconds
        if seconds > LONG:
            warning.append(f"All of them take about {_hours(seconds)}, and more if {self.crm} runs out of calls for "
                           "the day: then it waits, and carries on by itself. Leave the computer on. If it is cut off, "
                           "nothing is lost, and you can go on where it stopped.")  # fmt: skip
        changes = [f"CHANGE {len(fixes)}"] * bool(fixes)
        phrase = " AND ".join([f"MERGE {len(todo)}"] * bool(todo) + changes)
        trial = " AND ".join([f"TRY {TRY}", *changes]) if len(todo) > TRY else ""
        files = cleanup.saved_files(self.conn, self.tenant, run_id)
        shown = json.dumps([run_id, r["account"], who, phrase, trial, fixes, merges, warning, files], sort_keys=True)
        return Confirmation(run_id, r["account"], who, phrase, fixes, merges, saved, run / cleanup.AFTER_CSV, warning,
                            hashlib.sha256(shown.encode()).hexdigest(), pairs, trial, True, run / PLANNED)  # fmt: skip

    def _skipped(self, run_id: str) -> int:
        """How many of a run's merges its manager left out."""
        return sum(map(cleanup.skipped, cleanup.merges(self.conn, self.tenant, run_id)))

    def _still_yes(self, todo: Sequence[tuple[str, str, str]]) -> None:
        """A pair answered no or not sure after the plan was made is never merged, nor one whose two sides were swapped
        since: the last answer is the one that counts. A pair with no answer is on a newer list, which says nothing."""
        if not all((self.folder / n).is_file() for n in (worklist.MADE, worklist.MERGES)):
            return  # no list to say otherwise; the plan itself is checked whole
        asked = [p for p in worklist.proposals(self.folder) if p.kind == "merge"]
        now_id = cleanup.now_ids(self.conn, self.tenant, self.crm)
        last: dict[tuple[str, str, str], set[str]] = defaultdict(set)  # two rows can be one pair by now
        for p in asked:
            obj = worklist.OBJECT[p.record]
            last[obj, now_id(obj, _bare(p.record_id)), now_id(obj, _bare(p.merge_record_id))].add(p.decision)
        # By the ids of today, like `last`: a trial may have moved the record that the rest of a group goes into.
        into = {(obj, now_id(obj, gone)): now_id(obj, keep) for obj, keep, gone in todo
                if now_id(obj, gone) != now_id(obj, keep)}  # another cleanup may have made the two one

        def ends(obj: str, i: str) -> str:
            while (obj, i) in into:
                i = into[obj, i]
            return i

        no = "a pair in this plan was answered no after it was made: plan the cleanup again"
        for (obj, gone), keep in into.items():
            here, there = last[obj, keep, gone], last[obj, gone, keep]
            if (here | there) & {"no", "not sure"}:
                raise wb.WritebackError(no)
            if "yes" in there:
                raise wb.WritebackError("a pair in this plan now keeps the other record: plan the cleanup again")
        if any("no" in said and a != b and ends(obj, a) == ends(obj, b) for (obj, a, b), said in last.items()):
            raise wb.WritebackError(no)  # two that would be one through a third

    def after(self, run_id: str) -> list[dict[str, object]]:
        """The after file's rows as data (`cleanup.AFTER_HEADER`): each value a record ends up with, and in
        `value_replaced` the one the CRM will no longer hold."""
        return cleanup.after_rows(self.conn, self.tenant, run_id, self.run_folder(run_id))

    # --- the change, and after it ---

    def apply(self, run_id: str, *, name: str, phrase: str, digest: str, user: str,
              tell: Callable[[int, int], None] = lambda n, of: None) -> cleanup.Outcome:  # fmt: skip
        """Carry out a plan. `name` and `phrase` are what a person typed, `digest` is the confirmation they were
        shown, and `user` is the account they were signed in with, for the record."""
        asked = self.confirmation(run_id)
        if digest != asked.digest:
            raise wb.WritebackError("this is not what the approver was shown; nothing changed: open it again")
        asked.check_name(name)
        few = asked.check_phrase(phrase)
        updates = {op for op in self.connection.provider.writes if op.startswith("update")}
        calls = len(wb.batches(self.adapter, asked.corrections))
        once = partial(self.approved, {self.adapter.merges[obj] for obj in asked.pairs}, attempts=1,
                       timeout=self.merge_seconds)  # fmt: skip
        return cleanup.apply(self.conn, self.tenant, self.adapter, run_id, folder=self.run_folder(run_id),
                             who=f"{review.full_name(name)} ({user})", client=self.approved(updates, calls),
                             once=once, few=few, pace=self.pace, tell=tell)  # fmt: skip

    def check(self, run_id: str, *, now: datetime | None = None) -> cleanup.Outcome:
        """Settle what a stopped run left unsettled, by reading the CRM."""
        return cleanup.check(self.conn, self.tenant, self.adapter, run_id, client=self.client,
                             folder=self.run_folder(run_id), now=now, pace=Pace(sleep=self.pace.sleep))  # fmt: skip

    def save_result(self, run_id: str) -> tuple[Path, Path, bool]:
        """Write `result.csv` and `after-live.csv`. Returns both, and whether the CRM could be read for the second."""
        run = self.run_folder(run_id)
        try:
            cleanup.save_result(self.conn, self.tenant, self.adapter, run_id, client=self.client, folder=run)
        except (CallFailed, wb.WritebackError):
            return run / cleanup.RESULT_CSV, run / cleanup.LIVE_CSV, False
        return run / cleanup.RESULT_CSV, run / cleanup.LIVE_CSV, True


def _bare(record_id: object) -> str:
    return str(record_id).split(":", 1)[-1]


def _settled(declined: Collection[tuple[str, frozenset[str]]], obj: str, t: twins.Twin) -> str | None:
    return "no" if (obj, frozenset((t.keep.id, t.merge.id))) in declined else None


def _id(row: Mapping[str, Any]) -> object:
    return row.get("lead_id") or row.get("contact_id") or row.get("opp_id")


def listed(parts: Sequence[str]) -> str:
    return " and ".join([", ".join(parts[:-1]), parts[-1]] if len(parts) > 1 else parts)


# What a person looks at first when two records disagree.
TELLS = re.compile(r"amount|stage|status|close|name|mail|phone|title|domain|website|owner|currency", re.IGNORECASE)
SHOWN = 6


def disagree(lost: Sequence[tuple[str, str, str]]) -> str:
    """What a merge leaves out, for the last question: each field, the value that goes and the one that stays."""
    if not lost:
        return "They disagree on nothing"
    first = sorted(lost, key=lambda x: not (cleanup.asks(x[0], x[1]) or TELLS.search(x[0])))
    some = "; ".join(f"{field} {_short(gone)!r} (stays {_short(stays)!r})" for field, gone, stays in first[:SHOWN])
    more = f"; and {len(lost) - SHOWN} more in {cleanup.AFTER_CSV}" if len(lost) > SHOWN else ""
    return f"{len(lost)} value(s) are left out: {some}{more}"


def _short(value: str) -> str:
    value = " ".join(value.split())
    return value if len(value) <= 60 else f"{value[:57]}..."


def _question(before: Mapping[str, cleanup.Snapshot], dropped: Sequence[tuple[str, str, str]], p: cleanup.Pair,
              names: Mapping[str, str]) -> str:  # fmt: skip
    doubt = f"{DOUBT}{p.why}." if p.suggestion == "check first" else ""
    doubt += f" {_through(before, p)}" if p.via else ""
    return (f"merge {cleanup.RECORD[p.object]} {_label(before[p.merge], p.object, p.merge, names)} into "
            f"{_label(before[p.keep], p.object, p.keep, names)}. {disagree(dropped)}.{doubt}")  # fmt: skip


def _through(before: Mapping[str, cleanup.Snapshot], p: cleanup.Pair) -> str:
    return f"You said it is the same as {_named(before, p.via, p)}, which goes into that one too."


def _doubt(before: Mapping[str, cleanup.Snapshot], p: cleanup.Pair) -> str:
    """What the manager should look at before a yes: why the two may not be one, and a third record in between."""
    why = f"{p.why}." if p.suggestion == "check first" else ""
    return f"{why} The list says it is the same as {_named(before, p.via, p)}, which goes into that one too.".strip() \
        if p.via else why


def _named(before: Mapping[str, cleanup.Snapshot], i: str, p: cleanup.Pair) -> str:
    return cleanup.title(before[i], p.object) or "(no name)"


def _hours(seconds: float) -> str:
    if seconds < 5400:
        return f"{seconds / 60:.0f} minutes"
    return f"{seconds / 3600:.0f} hours" if seconds < 48 * 3600 else f"{seconds / 86400:.0f} days"


def _label(s: cleanup.Snapshot, obj: str, rid: str, names: Mapping[str, str]) -> str:
    return f"{cleanup.title(s, obj) or '(no name)'!r} ({_about(s, obj, rid, names)})"


def _about(s: cleanup.Snapshot, obj: str, rid: str, names: Mapping[str, str]) -> str:
    linked = ", ".join(f"{len(ids)} {kind}" for kind, ids in sorted(s.links.items())
                       if cleanup.LABELLED not in kind) or "nothing linked"
    v = s.values
    if obj == "opportunities":
        known = (f"amount {v.get('amount', 'not set')}, stage {v.get('dealstage', 'not set')}, closes "
                 f"{days.shown(v.get('closedate', 'not set'))}")  # fmt: skip
    else:
        known = v.get("domain") or v.get("Website", "no domain") if obj == "accounts" else (
            v.get("email") or v.get("Email", "no email"))  # fmt: skip
    where = [names.get(i) or f"company {i}" for i in twins.companies(s, obj)] or list(filter(None, [v.get("Company")]))
    if obj != "accounts" and where:
        known = f"at {listed(where)}, {known}"
    return f"{known}, id {rid}, {linked}"


def rest(conn: sqlite3.Connection, tenant: str, crm: str, run_id: str) -> int:
    """How many merges a run can still go on with (`cleanup.rest`)."""
    return cleanup.rest(conn, tenant, wb.ADAPTERS[crm], run_id)


def left_by(conn: sqlite3.Connection, tenant: str, run_id: str, folder: Path) -> list[tuple[str, str]]:
    """The records a run's merges left, from its result file: what became one, and where that opens in the CRM."""
    run, kinds = wb.run(conn, tenant, run_id), {name: obj for obj, name in cleanup.RECORD.items()}
    with (folder / cleanup.RESULT_CSV).open(encoding="utf-8-sig", errors="replace", newline="") as f:
        rows = [r for r in csv.DictReader(f) if r.get("change") == "merge" and r.get("record") in kinds
                and r.get("outcome") == cleanup.OUTCOMES["merged"] and r.get("result_record_id")]  # fmt: skip
    last = {(r["record"], r["record_id"]): r for r in rows}  # of those that went into one record, the last
    return [(f"{r['record']} {r['name']}", cleanup.MERGERS[run["crm"]].page(
        run["account"], kinds[r["record"]], r["result_record_id"])) for r in last.values()]  # fmt: skip


def progress(db: Path, tenant: str, run_id: str) -> tuple[str, Mapping[str, int], Mapping[str, int]]:
    """A run's status, and how many corrections and merges are in each state, from the journal alone. It takes no
    lock, so it can be read while the run is going."""
    conn = warehouse.connect(db)
    try:
        status = cleanup.run_status(conn, tenant, run_id)
        fixes = Counter(map(cleanup.status, wb.rows(conn, tenant, run_id, *wb.STATUSES)))
        return status, fixes, Counter(m["status"] for m in cleanup.merges(conn, tenant, run_id))
    finally:
        conn.close()


@contextmanager
def opened(tenant: str, crm: str, *, db: Path, out: Path, env: Mapping[str, str] | None = None,
           transport: Transport | None = None, sleep: Callable[[float], None] = time.sleep,
           audit: guard.ListAudit | None = None, monitor: Monitor | None = None,
           area: str = "cleanup") -> Iterator[Desk]:  # fmt: skip
    """Open one business's cleanup (or `area`: its load of a file), holding the write-back lock so no two of a cleanup,
    a load and a write-back run at once.
    What was allowed and refused is added to each touched run's `audit.jsonl` at the end."""
    if not ig.NAME.fullmatch(tenant):
        raise wb.WritebackError("bad tenant id")
    if crm not in wb.ADAPTERS:
        raise wb.WritebackError("GTM Stack can't write to that CRM")
    send, log, watch = Meter(transport or UrllibTransport()), audit or guard.ListAudit(), monitor or Monitor()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(db)
    folder, d = out / area / tenant / crm, None
    try:
        warehouse.migrate(conn)
        shared = out / "writeback" / tenant / crm
        shared.mkdir(parents=True, exist_ok=True)
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)  # everything under it is the business's own data: only this account may read it
        with sync.lock(shared / "writeback.lock"):
            c = ig.get(conn, tenant, wb.provider_name(crm))

            def approved(ops: set[str], calls: int, **kw: Any) -> Client:
                return ig.client(c, transport=send, audit=log, monitor=watch, env=env, sleep=sleep,
                                 approve=guard.approver(ops, calls), **kw)  # fmt: skip

            reads = ig.client(c, transport=send, audit=log, monitor=watch, env=env, sleep=sleep)
            pace = Pace(send, partial(cleanup.MERGERS[crm].look, reads), sleep)
            d = Desk(tenant, crm, out, folder, conn, c, reads, approved, pace, log)
            yield d
    except (ig.IntegrationError, sync.Busy) as err:
        raise wb.WritebackError(str(err)) from None
    except CallFailed as err:
        raise wb.WritebackError(f"a CRM read failed ({wb.error_code(err)})") from None
    finally:
        conn.close()
        for run in {folder / "runs" / i for i in (d.touched if d else ())}:
            if run.is_dir():
                with (run / "audit.jsonl").open("a", encoding="utf-8") as f:
                    f.writelines(json.dumps(r) + "\n" for r in log.records)
