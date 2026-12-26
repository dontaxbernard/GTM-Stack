"""What the page's buttons do (`page.py`), with no HTTP in it: each one runs the same code as its command.

    read, read_files    `crm_import` (or `crm_sync`, for a CRM kept by the schedule), then the lists to answer
    say                 one answer, saved to the cleanup's own lists as it is given
    get_ready           `crm_cleanup --plan`: every affected record saved before and after; the CRM is only read
    ask, hear           `crm_cleanup --ask` and `--answer`: the page the manager gets, and what they said
    question, clean     `crm_cleanup --apply`: what whoever starts it reads and types, then the change itself
    settle              `crm_cleanup --check`
    results, look       what all of it came to, and `missed_revenue`, which finds the deals nobody is working

Anything that reads or changes a CRM runs in the background, one at a time. A key pasted into the page is held in
memory: for the one read, or, where cleaning is turned on, until the page closes.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import crm_import, crm_sync, missed_revenue, run_health, totals
from gtm_stack.core.client import Monitor, Transport
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import cleanup, csv_desk, desk, review, trail, worklist
from gtm_stack.data import warehouse
from gtm_stack.quality import review_lists

NAMES = {"hubspot": "HubSpot", "salesforce": "Salesforce", "csv": "your files"}
KEYS = {"hubspot": ("HUBSPOT_TOKEN",),
        "salesforce": ("SALESFORCE_INSTANCE_URL", "SALESFORCE_CLIENT_ID", "SALESFORCE_CLIENT_SECRET")}  # fmt: skip
# What signs in to read, by what signs in to clean. A Salesforce access token only cleans.
BOTH = {("hubspot", "token"): "HUBSPOT_TOKEN", ("salesforce", "client_id"): "SALESFORCE_CLIENT_ID",
        ("salesforce", "client_secret"): "SALESFORCE_CLIENT_SECRET"}  # fmt: skip
UNSETTLED = ("sending", "merged_check")
# What a command tells someone at a terminal, as what to do on the page.
PLAIN = (("; add --dates mdy or --dates dmy", ". Choose what such a date means, then read the files again"),
         (" or add IMPORT_ARGS=--end-follow-ups to contact them no further",
          " or tick the box that stops contacting them"), (" (runbook section 2c)", ""),
         (" (setting max_merges)", ""), (" (setting max_adds)", ""), (" (--currency USD)", " under More choices"),
         (": plan the load again", ": choose the files again"),
         (": plan again", ": get it ready again"),
         (": plan the cleanup again", ": get it ready again"))  # fmt: skip


@dataclass
class Job:
    """One thing going on in the background."""

    doing: str
    started: float
    run_id: str = ""  # the cleanup it carries out, for its progress
    far: Callable[[Path, str, str], tuple[str, Mapping[str, int], Mapping[str, int]]] = desk.progress
    over: bool = False
    note: str = ""  # why it is waiting, while it is


@dataclass(frozen=True)
class Ready:
    """A cleanup that waits for the approver, and the answers it was made from."""

    crm: str
    run_id: str
    answers: str  # `Work.mark` when it was made: an answer changed since makes it out of date
    blocked: Sequence[tuple[str, str]]  # pair, why
    left_out: Sequence[str] = ()  # values with a yes that are not written, each with why
    waiting: int = 0  # merges with a yes that wait for the next cleanup


@dataclass
class Last:
    """The last cleanup that was started, from the journal."""

    run_id: str
    fixes: Mapping[str, int]
    merges: Mapping[str, int]
    open: bool = False  # it died part way, so what it did has to be read from the CRM first
    newer: bool = False  # it changed the CRM after the lists were made, so they are out of date

    rest: int = 0  # merges with a yes that it can still go on with, after a trial or when it was stopped
    pages: Sequence[tuple[str, str]] = ()  # what its merges left, by name with where it opens in the CRM

    @property
    def unsettled(self) -> int:
        return sum(self.fixes.get(s, 0) + self.merges.get(s, 0) for s in UNSETTLED)


def seen(p: worklist.Proposal) -> str:
    """What one question asked, as a digest: an answer counts for exactly that. Not the answer so far, nor the value
    typed for it, so that a second click on the same button is the same answer."""
    return hashlib.sha256(json.dumps(asdict(p) | {"decision": "", "change_to": ""}).encode()).hexdigest()


def ready(asked: Sequence[worklist.Proposal]) -> dict[str, list[worklist.Proposal]]:
    """The corrections with no answer yet whose value our lists back up, by "company website" and the like."""
    out: dict[str, list[worklist.Proposal]] = {}
    for p in asked:
        if p.kind == "correct" and not p.decision and p.change_to:
            out.setdefault(f"{p.record} {p.field}", []).append(p)
    return out


def seen_all(some: Sequence[worklist.Proposal]) -> str:
    return hashlib.sha256("".join(seen(p) + p.change_to for p in some).encode()).hexdigest()


def plain(said: str) -> str:
    for old, new in PLAIN:
        said = said.replace(old, new)
    return said


@dataclass
class Work:
    tenant: str
    out: Path
    db: Path
    env: dict[str, str]
    mapping: Path | None = None
    transport: Transport | None = None
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    job: Job | None = None
    ready: Ready | None = None
    said: str = ""  # shown once, at the top of the next page
    bad: bool = False
    log: list[str] = field(default_factory=list)  # what the last read printed
    retry: str = ""  # the source whose read failed, to offer again
    leaves_out: bool = False  # the files left out people who are part way through being contacted

    # --- where things are ---

    def running(self) -> bool:
        return self.job is not None and not self.job.over

    def folder(self, crm: str) -> Path:
        return self.out / "cleanup" / self.tenant / crm

    def current(self) -> str | None:
        """The source read last."""
        made = [(p.stat().st_mtime_ns, c) for c in NAMES for p in [self.folder(c) / worklist.MADE] if p.is_file()]
        return max(made)[1] if made else None

    def connection(self, crm: str) -> ig.Connection | None:
        """The business's way to change this CRM, when cleaning is turned on."""
        if crm not in wb.ADAPTERS or not self.db.is_file():
            return None
        conn = warehouse.connect(self.db)
        try:
            warehouse.migrate(conn)
            c = ig.get(conn, self.tenant, wb.provider_name(crm))
            return c if c.enabled else None
        except ig.IntegrationError:
            return None
        finally:
            conn.close()

    def keys(self, crm: str) -> tuple[dict[str, str], bool]:
        """What signs in to clean (`token`, or `client_id` and `client_secret`) with the setting that holds each, and
        whether all are here. Empty where cleaning is not turned on."""
        c = self.connection(crm)
        names = {k: ref.removeprefix("env:") for k, ref in c.secret_refs.items()} if c else {}
        return names, bool(names) and all(self.env.get(name) for name in names.values())

    def last(self, crm: str) -> Last | None:
        if not self.db.is_file():
            return None
        conn = warehouse.connect(self.db)
        try:
            warehouse.migrate(conn)
            r = conn.execute("SELECT run_id, status FROM crm_cleanups WHERE tenant = ? AND crm = ? AND status != "
                             "'planned' ORDER BY rowid DESC LIMIT 1", (self.tenant, crm)).fetchone()  # fmt: skip
            if r is None:
                return None
            folder = self.folder(crm) / "runs" / r["run_id"]
            fixes = Counter(map(cleanup.status, wb.rows(conn, self.tenant, r["run_id"], *wb.STATUSES)))
            merges = Counter(m["status"] for m in cleanup.merges(conn, self.tenant, r["run_id"]))
            there = (folder / cleanup.RESULT_CSV).is_file()
            rest = desk.rest(conn, self.tenant, crm, r["run_id"]) if there and crm in wb.ADAPTERS else 0
            pages = desk.left_by(conn, self.tenant, r["run_id"], folder) if rest else ()
        finally:
            conn.close()
        result, made = folder / cleanup.RESULT_CSV, self.folder(crm) / worklist.MADE
        newer = there and made.is_file() and result.stat().st_mtime_ns > made.stat().st_mtime_ns
        return Last(r["run_id"], fixes, merges, open=r["status"] == "applying" or not there, newer=newer,
                    rest=rest, pages=pages)  # fmt: skip

    # shortcut: the whole synced copy is read for every screen (0.1 s at 20,000 companies); read only the companies on
    # the screen when a business passes about 200,000.
    def tables(self, crm: str) -> dict[str, list[dict[str, Any]]]:
        conn = warehouse.connect(self.out / "crm" / crm / "warehouse.db")
        try:
            return {t: [r for r in warehouse.rows(conn, t) if r["deleted_in_crm_at"] is None]
                    for t in crm_import.OBJECTS}  # fmt: skip
        finally:
            conn.close()

    # --- in the background ---

    def _go(self, doing: str, run: Callable[[], str], *, run_id: str = "", far: Any = desk.progress) -> None:
        """Start `run`, which returns what to tell the person, or raises `WritebackError` with why not."""
        job = self.job = Job(doing, self.clock(), run_id, far)
        self.said = ""

        def work() -> None:
            bad = True
            try:
                said, bad = run(), False
            except wb.WritebackError as err:
                said = plain(str(err))[:1].upper() + plain(str(err))[1:]
            except (Exception, SystemExit) as err:  # a command's own way out: the page must not wait for it for ever
                said = f"Something went wrong ({type(err).__name__})"
            self.said, self.bad, job.over = said if said.endswith(".") else said + ".", bad, True

        # Not a daemon: a change under way is finished, not cut off, when the program is asked to stop.
        threading.Thread(target=work).start()

    def read(self, crm: str, given: Mapping[str, str]) -> None:
        """Read a CRM with the keys someone pasted, or those already on this computer."""
        names, _ = self.keys(crm)
        env = self.env | {k: given[k].strip() for k in KEYS[crm] if given.get(k, "").strip()}
        for kind, name in names.items():  # what reads also cleans, so it is pasted once
            if reads := BOTH.get((crm, kind)):
                env[reads] = self.env[name] = env.get(reads) or self.env.get(name, "")
        args = ["--crm", crm, "--out", str(self.out), *(["--mapping", str(self.mapping)] if self.mapping else [])]

        def run() -> int:
            if sync.has_history(self.out / "crm" / crm / "warehouse.db", crm):  # kept by crm-sync: bring it up to date
                return crm_sync.main([*args, "--mode", "full"], env=env, transport=self.transport, say=self.log.append)
            return crm_import.main(args, env=env, transport=self.transport, say=self.log.append)

        self._go(f"Reading {NAMES[crm]}", lambda: self._read(crm, run))

    def read_files(self, folder: Path, *, dates: str, end_follow_ups: bool) -> None:
        args = ["--crm", "csv", "--out", str(self.out), "--db", str(self.db)]
        args += ["--mapping", str(self.mapping)] if self.mapping else []
        args += ["--dates", dates] if dates else []
        args += ["--end-follow-ups"] if end_follow_ups else []
        self._go("Reading your files", lambda: self._read("csv", lambda: crm_import.main(
            [*args, "--files", str(folder)], env=self.env, say=self.log.append)))  # fmt: skip

    def _read(self, crm: str, run: Callable[[], int]) -> str:
        self.log.clear()
        self.retry, self.leaves_out = crm, False
        if run() != 0:
            why = next((x.split("FAILED: ", 1)[1] for x in self.log if "FAILED: " in x), "something went wrong")
            self.leaves_out = "--end-follow-ups" in why
            raise wb.WritebackError(f"your customers were not read: {why}. Nothing in your CRM changed")
        more = self._lists(crm)
        self.retry = ""
        return f"Done: {NAMES[crm]} read. {more}".strip()

    def _lists(self, crm: str) -> str:
        """New lists to answer, keeping each earlier answer to a question that is still the same."""
        folder, more = self.folder(crm), ""
        try:
            old = worklist.proposals(folder)
        except wb.WritebackError:
            old = []
        self.ready = None
        made = crm == csv_desk.CRM
        if made:
            with self._desk(crm) as d:
                d.make_lists()
        elif self.keys(crm)[1]:
            try:
                with self._desk(crm) as d:
                    d.make_lists()
                made = True
            except wb.WritebackError as err:
                more = f"Missing details could not be looked up: {plain(str(err))}."
        if not made:
            accounts, contacts, deals = self.tables(crm).values()
            rows = review_lists.merge_rows(accounts, contacts, deals,
                                           review_lists.duplicates(accounts, contacts, deals))  # fmt: skip
            worklist.save(folder, worklist.companies(rows), worklist.answered(folder) if old else [],
                          worklist.said_no(folder, ()))  # fmt: skip
        new = {_same(p): p for p in worklist.proposals(folder)}
        kept = {n.id: worklist.Answer(p.decision, p.change_to if p.kind == "correct" else None,
                                      swap=p.record_id != n.record_id)
                for p in old if p.decision for n in [new.get(_same(p))] if n is not None}  # fmt: skip
        worklist.answer(folder, kept)
        return more

    # --- the results ---

    def results(self) -> list[totals.Totals]:
        """What was done, for each CRM (or the files) that was ever read or cleaned."""
        if not self.db.is_file() and not any(map(self.was_read, NAMES)):
            return []
        conn = warehouse.connect(self.db)
        try:
            warehouse.migrate(conn)
            every = [totals.build(conn, self.tenant, crm, self.out / "crm" / crm) for crm in NAMES]
        finally:
            conn.close()
        return [t for t in every if t.looked or not t.fixes.none or self.was_read(t.crm)]

    def was_read(self, crm: str) -> bool:
        return (self.out / "crm" / crm / "warehouse.db").is_file()

    def look(self, crm: str) -> None:
        """Make the missed-revenue list from the last copy of the CRM. It reads no CRM and contacts nobody."""

        def run() -> str:
            self.log.clear()
            args = ["--tenant", self.tenant, "--crm", crm, "--out", str(self.out), "--db", str(self.db)]
            if missed_revenue.main(args, env=self.env, say=self.log.append) != 0:
                why = self.log[-1].removeprefix("missed-revenue: refused: ")
                if "; run make " in why:  # a command; on the page it is the first step
                    why = f"{why.split('; run make ')[0]}. Read {NAMES[crm]} again on the first page, then look again"
                raise wb.WritebackError(why)
            return "Done looking. The numbers below are up to date"

        self._go("Looking for deals nobody is working", run)

    # --- answers ---

    def say(self, crm: str, which: str, shown: str, said: str, change_to: str | None = None) -> None:
        """Save one answer: yes, no, not sure, guess (yes to what we think it is), or swap (keep the other record of
        the pair)."""
        shared = self.out / "writeback" / self.tenant / crm
        shared.mkdir(parents=True, exist_ok=True)
        try:
            with sync.lock(shared / "writeback.lock"):  # as the command does: one writer at a time
                self.ready = None  # it was made from the answers as they were
                p = next((p for p in worklist.proposals(self.folder(crm)) if p.id == which), None)
                if p is None or seen(p) != shown:
                    raise wb.WritebackError("this question changed since you opened the page")
                worklist.answer(self.folder(crm), {which: worklist.Answer(p.decision, swap=True) if said == "swap"
                                                   else worklist.Answer("yes", p.guess) if said == "guess"
                                                   else worklist.Answer(said, change_to)})  # fmt: skip
        except sync.Busy:
            raise wb.WritebackError("another program is using the lists: try again in a minute") from None

    def say_all(self, crm: str, name: str, said: str, shown: str) -> int:
        """One answer for every correction of a field that is ready and still has none: yes to the value we propose, or
        no. A guess is never among them. Returns how many."""
        shared = self.out / "writeback" / self.tenant / crm
        shared.mkdir(parents=True, exist_ok=True)
        try:
            with sync.lock(shared / "writeback.lock"):
                some = ready(worklist.proposals(self.folder(crm))).get(name, [])
                if not some or seen_all(some) != shown:
                    raise wb.WritebackError("this list changed since you opened the page")
                self.ready = None
                worklist.answer(self.folder(crm), {p.id: worklist.Answer(said) for p in some})
        except sync.Busy:
            raise wb.WritebackError("another program is using the lists: try again in a minute") from None
        return len(some)

    def mark(self, crm: str) -> str:
        return review.lists_mark(self.folder(crm) / n for n in (worklist.MERGES, worklist.FIXES))

    # --- the cleanup ---

    @contextmanager
    def _desk(self, crm: str) -> Iterator[desk.Desk | csv_desk.CsvDesk]:
        """The cleanup, open for one step, which leaves a health record as the command's steps do."""
        monitor, audit, ok = Monitor(), guard.ListAudit(), False
        try:
            with self._open(crm, audit=audit, monitor=monitor) as d:
                yield d
            ok = True
        finally:
            run_health.record(self.out, "crm-cleanup", ok=ok, monitor=monitor,
                              refused=sum(1 for r in audit.records if r["decision"] == "deny"))  # fmt: skip

    def _open(self, crm: str, **kw: Any) -> AbstractContextManager[desk.Desk | csv_desk.CsvDesk]:
        if crm == csv_desk.CRM:
            return csv_desk.opened(self.tenant, db=self.db, out=self.out)
        return desk.opened(self.tenant, crm, db=self.db, out=self.out, env=self.env, transport=self.transport,
                           sleep=self.sleep, **kw)  # fmt: skip

    def get_ready(self, crm: str) -> None:
        def run() -> str:
            answers = self.mark(crm)
            with self._desk(crm) as d:
                self._hear(d)
                p = d.plan()
            stop = [(f"{x.merge_name or x.merge} into {x.keep_name or x.keep}", why) for x, why in p.blocked]
            if not p.fixes and not p.pairs:
                raise wb.WritebackError(" ".join(["nothing is left to change.",
                                                  *(f"Not merging {a}: {b}." for a, b in stop),
                                                  *(f"Not changing {x}." for x in p.left_out)]))  # fmt: skip
            self.ready = Ready(crm, p.run_id, answers, stop, p.left_out, p.waiting)
            if crm == csv_desk.CRM:
                return "Ready to look over. A copy of your files as they are is saved, and the files are not changed"
            return "Ready to look over. A copy of every record that would change is saved. Nothing has changed yet"

        self.ready = None
        self._go("Making a clean copy of your files" if crm == csv_desk.CRM else
                 "Saving a copy of every record that would change", run)  # fmt: skip

    def _hear(self, d: desk.Desk | csv_desk.CsvDesk) -> None:
        """Show why a cleanup is waiting for the CRM."""
        if isinstance(d, desk.Desk) and (job := self.job):
            d.pace.tell = partial(setattr, job, "note")

    def go_on(self, crm: str, run_id: str) -> None:
        """Ask about what is left of a cleanup, after a trial or when it was stopped."""
        self.ready = Ready(crm, run_id, self.mark(crm), ())

    # --- the manager's yes ---

    def ask(self, crm: str, by: str) -> None:
        """Write the page that asks the manager about the cleanup that is ready."""
        r = self._current()
        with self._desk(crm) as d:
            assert isinstance(d, desk.Desk)  # nosec B101 - `page_review` asks about a CRM only
            d.ask(r.run_id, by)

    def hear(self, crm: str, pasted: str) -> None:
        r = self._current()
        with self._desk(crm) as d:
            assert isinstance(d, desk.Desk)  # nosec B101 - as above
            heard = d.hear(r.run_id, pasted)
        self.said = f"{heard.manager} sent it back" if heard.status == "returned" else (
            f"{heard.manager} approved {heard.said(yes=True)}"
            + (f", and skipped {heard.said(yes=False)}" if heard.skipped else ""))  # fmt: skip
        self.said, self.bad = self.said + ".", heard.status == "returned"

    def asked(self, crm: str) -> review.Review | None:
        """The request about the cleanup that is ready. One that was asked about before the page was last closed is
        ready again, while the answers it was made from are the same."""
        if crm not in wb.ADAPTERS or not self.db.is_file():
            return None
        conn = warehouse.connect(self.db)
        try:
            warehouse.migrate(conn)
            if self.ready is not None:
                return review.last(conn, self.tenant, desk.KIND, run_id=self.ready.run_id)
            r = review.last(conn, self.tenant, desk.KIND, crm=crm)
            if r is None or r.lists != self.mark(crm) or cleanup.run_status(conn, self.tenant, r.run_id) != "planned":
                return None
            stop = [(f"{m['merge_id']} into {m['keep_id']}", str(m["detail"]))
                    for m in cleanup.merges(conn, self.tenant, r.run_id) if m["status"] == "blocked"]  # fmt: skip
            self.ready = Ready(crm, r.run_id, r.lists, stop)
            return r
        finally:
            conn.close()

    def trail(self, crm: str) -> tuple[Path, list[dict[str, str]]]:
        conn = warehouse.connect(self.db)
        try:
            warehouse.migrate(conn)
            return (trail.save(conn, self.tenant, crm, self.folder(crm)),
                    trail.rows(conn, self.tenant, crm, self.folder(crm) / "runs"))  # fmt: skip
        finally:
            conn.close()

    def question(self) -> tuple[Ready, desk.Confirmation, list[dict[str, object]]]:
        """What the approver has to read, while it still matches the answers."""
        r = self._current()
        with self._open(r.crm) as d:
            return r, d.confirmation(r.run_id), d.after(r.run_id)

    def _current(self) -> Ready:
        r = self.ready
        if r is None or r.answers != self.mark(r.crm):
            self.ready = None
            raise wb.WritebackError("the answers changed, so this cleanup is out of date: get it ready again")
        return r

    def clean(self, crm: str, run_id: str, *, name: str, phrase: str, digest: str) -> None:
        """Change the CRM. `name` and `phrase` are what a person typed; `desk` checks both, and the digest, again."""

        def run() -> str:
            with self._desk(crm) as d:
                self._hear(d)
                done = d.apply(run_id, name=name, phrase=phrase, digest=digest, user=getpass.getuser())
                if isinstance(d, csv_desk.CsvDesk):
                    return "Your clean files are ready"
                d.save_result(run_id)
                if done.reason:
                    raise wb.WritebackError(f"it stopped early: {done.reason}")
                if done.status == "tried" and not done.merges["merged"]:
                    return "None of the merges you tried could be made. What happened to each change says why"
                if done.status == "tried":
                    return "The trial is done. Open the merged records in your CRM, then go on with the rest below"
            return f"{NAMES[crm]} is cleaned"

        self.ready = None  # a cleanup is confirmed once
        self._go("Saving your clean files" if crm == csv_desk.CRM else f"Cleaning {NAMES[crm]}", run, run_id=run_id)

    def settle(self, crm: str, run_id: str) -> None:
        def run() -> str:
            with self._desk(crm) as d:
                assert isinstance(d, desk.Desk)  # nosec B101 - only a CRM's cleanup is ever left unsettled
                done = d.check(run_id)
                d.save_result(run_id)
                if left := sum(done.fixes.get(s, 0) + done.merges.get(s, 0) for s in UNSETTLED):
                    raise wb.WritebackError(f"checked: {left} change(s) still need a look")
            return "Checked: what happened to every change is clear"

        self._go(f"Checking what happened in {NAMES[crm]}", run)

    def progress(self) -> tuple[int, int] | None:
        """Changes settled so far and in all, while a cleanup runs."""
        if self.job is None or not self.job.run_id:
            return None
        try:
            _, fixes, merges = self.job.far(self.db, self.tenant, self.job.run_id)
        except (sqlite3.Error, wb.WritebackError):
            return None
        todo = [Counter({k: n for k, n in some.items() if k not in ("declined", "blocked")})
                for some in (fixes, merges)]  # fmt: skip
        total = sum(sum(c.values()) for c in todo)
        return total - sum(c["planned"] + c["sending"] for c in todo), total


def _same(p: worklist.Proposal) -> tuple[object, ...]:
    """What makes two questions, a month apart, the same one: everything it was asked about, whichever record stays."""
    if p.kind == "correct":
        return p.id, p.name, p.value_now, p.guess
    d = p.details
    return p.id, frozenset((rid, name, *(d[f"{side}_{k}"] for k in ("domain", "contacts", "deals", "about")))
                           for side, rid, name in (("keep", p.record_id, p.name),
                                                   ("merge", p.merge_record_id, p.merge_name)))  # fmt: skip
