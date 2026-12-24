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

import hashlib
import json
import sqlite3
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.core.client import CallFailed, Client, Monitor, Transport, UrllibTransport
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import cleanup, hubspot, salesforce, worklist  # noqa: F401 (registers both providers)
from gtm_stack.data import warehouse
from gtm_stack.quality import review_lists

KEYS = {"accounts": "account_id", "contacts": "contact_id", "opportunities": "opp_id"}


@dataclass(frozen=True)
class Confirmation:
    """The last question: what will change, what is permanent, and what a person types to go ahead."""

    run_id: str
    account: str  # the CRM account it changes
    approver: str  # the only name that may approve, set by the business
    phrase: str  # typed exactly
    corrections: Sequence[Mapping[str, Any]]  # object, record_id, name, field, before, after
    merges: Sequence[str]  # one line per pair, every one of them
    before: Path
    after: Path
    warning: Sequence[str]
    digest: str  # of all the above and the saved files: `apply` refuses when it no longer matches

    def check_name(self, typed: str) -> None:
        if " ".join(typed.split()).casefold() != self.approver.casefold():
            raise wb.WritebackError("that is not the approver this business named; nothing changed")

    def check_phrase(self, typed: str) -> None:
        if typed.strip() != self.phrase:
            raise wb.WritebackError(f"not confirmed; nothing changed (the plan can be applied for {wb.PREVIEW_HOURS} "
                                    "hours)")  # fmt: skip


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
    waits: Mapping[str, Any]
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
        merges = review_lists.merge_rows(*people, found)
        # A record that may be merged away is not worth correcting first, unless someone said it is no duplicate.
        declined = cleanup.last_declined(self.conn, self.tenant, self.crm)
        going = {m.duplicate_id for m in found.matches if frozenset(
            i.split(":", 1)[-1] for i in (m.survivor_id, m.duplicate_id)) not in declined}  # fmt: skip
        names = {str(a["account_id"]).split(":", 1)[-1]: str(a["name"] or "") for a in tables["accounts"]}
        fixes: list[tuple[object, ...]] = []
        for obj, listed in wb.allowed(self.connection.settings, self.crm).items():
            fields = self.adapter.schema(self.client, obj, listed)
            wb.check_schema(fields, listed, obj)
            # GTM Stack's own number, never a person's to type.
            fields.pop(self.connection.settings.get("score_field", ""), None)
            rids = sorted(str(r[KEYS[obj]]).split(":", 1)[-1] for r in tables[obj] if r[KEYS[obj]] not in going)
            rids = [r for r in rids if self.adapter.valid_id(r)]
            current: dict[str, Any] = {}
            for i in range(0, len(rids) if fields else 0, self.adapter.batch):
                current |= self.adapter.read(self.client, obj, rids[i:i + self.adapter.batch], list(fields))
            whose = names if obj == "accounts" else {
                str(r[KEYS[obj]]).split(":", 1)[-1]: f"at {names.get(str(r['account_id']).split(':', 1)[-1], '')}"
                for r in tables[obj]}  # fmt: skip
            fixes += worklist.fix_rows(obj, fields, current, whose, self.crm)
        worklist.save(self.folder, merges, fixes, declined)
        return len(merges), len(fixes)

    def _tables(self) -> dict[str, list[dict[str, Any]]]:
        path = self.out / "crm" / self.crm / "warehouse.db"
        if not path.is_file():
            raise wb.WritebackError(f"there is no synced copy of the CRM: run make crm-sync CRM={self.crm} first")
        conn = warehouse.connect(path)
        try:
            warehouse.migrate(conn)
            return {t: [r for r in warehouse.rows(conn, t) if r["deleted_in_crm_at"] is None] for t in KEYS}
        finally:
            conn.close()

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
        yes, no = ([cleanup.Pair(now_id(p.keep), now_id(p.merge), p.keep_name, p.merge_name, p.suggestion, p.why)
                    for p in some if now_id(p.keep) != now_id(p.merge)] for some in (yes, no))  # fmt: skip
        no = list({frozenset((p.keep, p.merge)): p for p in no}.values())  # two may have become one pair
        changes = [wb.Change(x.object, own + now_id(x.record_id.removeprefix(own)), x.field, x.value, x.was, x.name)
                   if x.object == "accounts" else x for x in changes]  # fmt: skip
        made = cleanup.plan(self.conn, self.tenant, self.adapter, yes, no, changes, client=self.client,
                            runs=self.folder / "runs")  # fmt: skip
        self.touched.append(made.run_id)
        return made

    def confirmation(self, run_id: str) -> Confirmation:
        """What the approver reads and types. Refused when the plan may not be applied now."""
        run = self.run_folder(run_id)
        r, fixes, todo = cleanup.check_apply(self.conn, self.tenant, self.adapter, run_id, run)
        self._still_yes((m["keep_id"], m["merge_id"]) for m in todo)
        who = cleanup.approver(self.connection.settings)
        before, data = cleanup.load(run)
        names = cleanup.names_in(data)
        fixes = [{**x, "name": names[x["object"], x["record_id"]]} for x in fixes]
        dropped = Counter((x["record_id"], x["from_record_id"]) for x in self.after(run_id)
                          if x["record"] == "company" and x["what"] == "field")  # fmt: skip
        merges = [_question(before, dropped[p["keep"], p["merge"]], cleanup.Pair(**p)) for p in data["merges"]]
        saved = run / cleanup.BEFORE_CSV
        warning = ["You are about to change your live CRM."]
        if todo:
            unread = ", ".join(data["links_not_read"])
            warning += [
                f"{len(todo)} pair(s) of companies become one record each. MERGES ARE PERMANENT: {self.crm} can't "
                "separate them again, and neither can we.",
                "Where the two records disagree, your CRM keeps the value in the after file and drops the other for "
                "good. For some fields the CRM has its own rule or works the value out, and the after file says so.",
                "What is linked to either company moves to the one that stays. We read it back after each merge, and "
                "stop if anything we know of is missing. "
                + cleanup.MERGERS[self.crm].also_lost]  # fmt: skip
        if fixes:
            warning.append(f"{len(fixes)} field(s) are written over with the new value. These can be undone, except on "
                           "a company that is then merged.")  # fmt: skip
        warning.append(f"The old values stay saved in {saved}. Keep that file.")
        if todo:
            warning.append("For each company it holds every field and the id of each record linked to it. It doesn't "
                           "hold the text of notes and emails, and it can't undo a merge.")  # fmt: skip
            if unread:
                warning.append(f"We don't read links to {unread}, so the file doesn't list any, and we can't tell "
                               "whether they all move.")  # fmt: skip
        phrase = " AND ".join([f"MERGE {len(todo)}"] * bool(todo) + [f"CHANGE {len(fixes)}"] * bool(fixes))
        files = cleanup.saved_files(self.conn, self.tenant, run_id)
        shown = json.dumps([run_id, r["account"], who, phrase, fixes, merges, warning, files], sort_keys=True)
        return Confirmation(run_id, r["account"], who, phrase, fixes, merges, saved, run / cleanup.AFTER_CSV, warning,
                            hashlib.sha256(shown.encode()).hexdigest())  # fmt: skip

    def _still_yes(self, todo: Iterable[tuple[str, str]]) -> None:
        """A pair answered no after the plan was made is never merged: the last answer is the one that counts."""
        try:
            asked = worklist.proposals(self.folder)
        except wb.WritebackError:  # no list to say otherwise; the plan itself is checked whole
            return
        now_id = cleanup.now_ids(self.conn, self.tenant, self.crm)
        no = {frozenset(now_id(i.split(":", 1)[-1]) for i in (p.record_id, p.merge_record_id))
              for p in asked if p.kind == "merge" and p.decision == "no"}  # fmt: skip
        if any(frozenset(pair) in no for pair in todo):
            raise wb.WritebackError("a pair in this plan was answered no after it was made: plan the cleanup again")

    def after(self, run_id: str) -> list[dict[str, object]]:
        """The after file's rows as data (`cleanup.AFTER_HEADER`): each value a record ends up with, and in
        `value_replaced` the one the CRM will no longer hold."""
        return cleanup.after_rows(self.conn, self.tenant, run_id, self.run_folder(run_id))

    # --- the change, and after it ---

    def apply(self, run_id: str, *, name: str, phrase: str, digest: str, user: str) -> cleanup.Outcome:
        """Carry out a plan. `name` and `phrase` are what a person typed, `digest` is the confirmation they were
        shown, and `user` is the account they were signed in with, for the record."""
        asked = self.confirmation(run_id)
        if digest != asked.digest:
            raise wb.WritebackError("this is not what the approver was shown; nothing changed: open it again")
        asked.check_name(name)
        asked.check_phrase(phrase)
        updates = {op for op in self.connection.provider.writes if op.startswith("update")}
        calls = len(wb.batches(self.adapter, asked.corrections))
        return cleanup.apply(self.conn, self.tenant, self.adapter, run_id, folder=self.run_folder(run_id),
                             who=f"{asked.approver} ({user})", client=self.approved(updates, calls),
                             once=self.approved({"merge_companies"}, len(asked.merges), attempts=1,
                                                timeout=self.merge_seconds),
                             **self.waits)  # fmt: skip

    def check(self, run_id: str, *, now: datetime | None = None) -> cleanup.Outcome:
        """Settle what a stopped run left unsettled, by reading the CRM."""
        return cleanup.check(self.conn, self.tenant, self.adapter, run_id, client=self.client,
                             folder=self.run_folder(run_id), now=now, **self.waits)  # fmt: skip

    def save_result(self, run_id: str) -> tuple[Path, Path, bool]:
        """Write `result.csv` and `after-live.csv`. Returns both, and whether the CRM could be read for the second."""
        run = self.run_folder(run_id)
        try:
            cleanup.save_result(self.conn, self.tenant, self.adapter, run_id, client=self.client, folder=run)
        except (CallFailed, wb.WritebackError):
            return run / cleanup.RESULT_CSV, run / cleanup.LIVE_CSV, False
        return run / cleanup.RESULT_CSV, run / cleanup.LIVE_CSV, True


def _question(before: Mapping[str, cleanup.Snapshot], dropped: int, p: cleanup.Pair) -> str:
    doubt = f" CHECK FIRST: {p.why}." if p.suggestion == "check first" else ""
    return (f"merge {_label(before, p.merge)} into {_label(before, p.keep)}; {dropped} value(s) differ and only one "
            f"of each is kept.{doubt}")  # fmt: skip


def _label(before: Mapping[str, cleanup.Snapshot], rid: str) -> str:
    s = before[rid]
    linked = ", ".join(f"{len(ids)} {kind}" for kind, ids in sorted(s.links.items())
                       if cleanup.LABELLED not in kind) or "nothing linked"
    site = s.values.get("domain") or s.values.get("Website", "no domain")
    return f"{cleanup.title(s) or '(no name)'!r} ({site}, id {rid}, {linked})"


def progress(db: Path, tenant: str, run_id: str) -> tuple[str, Mapping[str, int], Mapping[str, int]]:
    """A run's status, and how many corrections and merges are in each state, from the journal alone. It takes no
    lock, so it can be read while the run is going."""
    conn = warehouse.connect(db)
    try:
        status = cleanup.run_status(conn, tenant, run_id)
        fixes = Counter(r["status"] for r in wb.rows(conn, tenant, run_id, *wb.STATUSES))
        return status, fixes, Counter(m["status"] for m in cleanup.merges(conn, tenant, run_id))
    finally:
        conn.close()


@contextmanager
def opened(tenant: str, crm: str, *, db: Path, out: Path, env: Mapping[str, str] | None = None,
           transport: Transport | None = None, sleep: Callable[[float], None] = time.sleep,
           audit: guard.ListAudit | None = None, monitor: Monitor | None = None) -> Iterator[Desk]:  # fmt: skip
    """Open one business's cleanup, holding the write-back lock so a cleanup and a write-back never run at once.
    What was allowed and refused is added to each touched run's `audit.jsonl` at the end."""
    if not ig.NAME.fullmatch(tenant):
        raise wb.WritebackError("bad tenant id")
    if crm not in wb.ADAPTERS:
        raise wb.WritebackError("GTM Stack can't write to that CRM")
    send, log, watch = transport or UrllibTransport(), audit or guard.ListAudit(), monitor or Monitor()
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = warehouse.connect(db)
    folder, d = out / "cleanup" / tenant / crm, None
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
            d = Desk(tenant, crm, out, folder, conn, c, reads, approved, {"sleep": sleep}, log)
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
