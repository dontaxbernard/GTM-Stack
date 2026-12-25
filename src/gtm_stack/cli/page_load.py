"""The page's screens for loading CSV files into the CRM (`page.py`): the same code as `make crm-load`, with buttons.

    /load            choose the files; then what was found, the rows to answer, and what would change
    /load/confirm    everything that will be added and changed, and the approver's name
    /load/sure       what it does, in words, and the exact change to type

It shows only where a business turned loading on (`max_adds`) for a CRM the page's own settings connect.
"""

from __future__ import annotations

import getpass
import html
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from gtm_stack import core as guard
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import page_view as view
from gtm_stack.cli import run_health
from gtm_stack.cli.page_work import NAMES, Work
from gtm_stack.core.client import Monitor
from gtm_stack.crm_writeback import cleanup, desk, load, load_run
from gtm_stack.data import warehouse

FILES = (load_run.BEFORE_CSV, load_run.AFTER_CSV, load_run.ADD_CSV, load_run.DIFFERENT_CSV, load_run.ROWS_CSV,
         load_run.RESULT_CSV, load_run.ADDED_CSV)  # fmt: skip
STOP = '<p><a class="button" href="/load">Stop, change nothing</a></p>'
SAYS = {"accounts": "Companies", "contacts": "People", "opportunities": "Deals"}
WORDS = {"name": "name", "domain": "website", "segment_id": "industry", "region": "country", "stage": "stage",
         "first_name": "first name", "last_name": "last name", "closed_at": "close date"}  # fmt: skip


@dataclass
class Loads:
    """Loading files, one CRM at a time."""

    work: Work
    crm: str = ""
    folder: Path | None = None  # the files chosen last
    options: load_run.Options = field(default_factory=load_run.Options)
    ready: load_run.Plan | None = None

    # --- what it knows ---

    def choices(self) -> list[str]:
        """The CRMs this business may load files into."""
        return [crm for crm in load.LOADERS if (c := self.work.connection(crm)) and wb.max_adds(c.settings)]

    def home(self, crm: str) -> Path:
        return self.work.out / load_run.AREA / self.work.tenant / crm

    def last(self, crm: str) -> tuple[str, Mapping[str, int], Mapping[str, int], bool] | None:
        """The last load that was started: its run, what became of its records and fields, and whether it was cut
        off."""
        conn = warehouse.connect(self.work.db)
        try:
            r = conn.execute("SELECT run_id FROM crm_loads WHERE tenant = ? AND crm = ? AND status != 'planned' "
                             "ORDER BY rowid DESC LIMIT 1", (self.work.tenant, crm)).fetchone()  # fmt: skip
            if r is None:
                return None
            status, adds, fixes = load_run.progress(conn, self.work.tenant, r["run_id"])
            return r["run_id"], adds, fixes, status == "applying"
        finally:
            conn.close()

    def file(self, crm: str, name: str) -> Path | None:
        """One of the files of the load on this CRM's screen."""
        last = self.last(crm) if crm in self.choices() else None
        run = self.ready.run_id if self.ready and self.crm == crm else last[0] if last else ""
        path = self.home(crm) / "runs" / run / name
        return path if run and name in FILES and path.is_file() else None

    # --- what it does ---

    @contextmanager
    def _desk(self) -> Iterator[desk.Desk]:
        w, monitor, audit, ok = self.work, Monitor(), guard.ListAudit(), False
        try:
            with desk.opened(w.tenant, self.crm, db=w.db, out=w.out, env=w.env, transport=w.transport, sleep=w.sleep,
                             audit=audit, monitor=monitor, area=load_run.AREA) as d:  # fmt: skip
                yield d
            ok = True
        finally:
            run_health.record(w.out, "crm-load", ok=ok, monitor=monitor,
                              refused=sum(1 for r in audit.records if r["decision"] == "deny"))  # fmt: skip

    def choose(self, crm: str, folder: Path, given: Mapping[str, str]) -> None:
        dates = given.get("dates", "")
        self.crm, self.folder = crm, folder
        self.options = load_run.Options(
            tuple(c for c in load_run.columns() if given.get(f"replace_{c.replace('.', '_')}") == "yes"),
            given.get("details") == "yes", dates if dates in ("mdy", "dmy") else None,
            given.get("currency", "").strip(), self.work.mapping)  # fmt: skip
        self.get_ready()

    def get_ready(self) -> None:
        """Match the files again, with the answers given so far."""
        if self.folder is None:
            raise wb.WritebackError("choose your files first")
        folder, self.ready = self.folder, None

        def run() -> str:
            with self._desk() as d:
                self.ready = load_run.plan(d, [folder], self.options)
            return f"Your files were read and compared with {NAMES[self.crm]}. Nothing has changed yet"

        self.work._go(f"Comparing your files with {NAMES[self.crm]}", run)

    def question(self, ready: load_run.Plan) -> load_run.Confirmation:
        with self._desk() as d:
            return load_run.confirmation(d, ready.run_id)

    def go(self, run_id: str, *, name: str, phrase: str, digest: str) -> None:
        def run() -> str:
            with self._desk() as d:
                done = load_run.apply(d, run_id, name=name, phrase=phrase, digest=digest, user=getpass.getuser())
                load_run.save_result(d, run_id)
            if done.reason:
                raise wb.WritebackError(f"it stopped early: {done.reason}")
            if missed := sum(some.get(s, 0) for some in (done.adds, done.fixes) for s in ("failed", "blocked")):
                raise wb.WritebackError(f"it finished, but {missed} change(s) were not made. What happened to each row "
                                        "says why")  # fmt: skip
            if unsettled(done.adds, done.fixes):
                raise wb.WritebackError("it finished, but some records need a look")
            return f"Your files are in {NAMES[self.crm]}"

        self.ready = None  # a load is confirmed once
        self.work._go(f"Adding your files to {NAMES[self.crm]}", run, run_id=run_id, far=load_run.settled_of)

    def settle(self, crm: str, run_id: str) -> None:
        self.crm = crm

        def run() -> str:
            with self._desk() as d:
                done = load_run.check(d, run_id)
                load_run.save_result(d, run_id)
            if done.reason or unsettled(done.adds, done.fixes):
                raise wb.WritebackError(done.reason or "checked: some records still need a look")
            return "Checked: what happened to every record is clear"

        self.work._go(f"Checking what happened in {NAMES[crm]}", run)

    # --- what it shows ---

    def screen(self, crm: str, page: Callable[[Sequence[bool]], tuple[int, int]],
               turn: Callable[[int, int], str], size: int) -> list[tuple[str, str, bool]]:  # fmt: skip
        """The steps for one CRM."""
        names, here = self.work.keys(crm)
        if not here:
            return [("Your key", view.key_box(crm, names, load=True), True)]
        last = self.last(crm)
        planned = self.ready is not None and self.crm == crm  # on another account: this one has nothing to check
        if last and not planned and (last[3] or last[1].get("sending")):
            return [("Check the last load", outcome(crm, *last), True),
                    ("Choose your files, if you connected another account since", chooser(crm), False)]
        if self.ready is None or self.crm != crm:
            before = [("The last load", outcome(crm, *last), True)] if last else []
            other = ("Use another key", view.key_box(crm, names, load=True), False)
            return [("Choose your files", chooser(crm), True), *before, other]
        out = [("What we found", found(crm, self.ready), True)]
        asked = load_run.questions(self.home(crm))
        if asked:
            at, pages = page([bool(q.said) for q in asked])
            cards = "".join(card(crm, q) for q in asked[(at - 1) * size:at * size])
            done = sum(bool(q.said) for q in asked)
            out.append((f"Rows that need your answer ({done} of {len(asked)} answered)",
                        "<p>These may be someone your CRM already has. A row with no answer is not loaded.</p>"
                        f"{cards}{turn(at, pages)}"
                        f"{view.button('/load/again', 'Use my answers')}", bool(asked)))  # fmt: skip
        go = ('<p><a class="button" href="/load/confirm">Look over every change</a></p>' if adds_up(self.ready) else
              "<p>There is nothing to add or change.</p>")  # fmt: skip
        return [*out, ("Load", go, True), ("Choose other files", chooser(crm), False)]


def adds_up(p: load_run.Plan) -> bool:
    return bool(p.changes or sum(n for (_, answer), n in p.answers.items() if answer == "add"))


def unsettled(adds: Mapping[str, int], fixes: Mapping[str, int]) -> int:
    return sum(adds.get(s, 0) for s in ("sending", "added", "added_check")) + fixes.get("sending", 0)


def chooser(crm: str) -> str:
    ticks = "".join(f'<label><input type="checkbox" name="replace_{c.replace(".", "_")}" value="yes"> '
                    f"{SAYS[c.split('.')[0]]}: {WORDS.get(c.split('.')[1], c.split('.')[1])}</label>"
                    for c in load_run.columns())  # fmt: skip
    return (
        '<form method="post" action="/load/files" enctype="multipart/form-data" autocomplete="off">'
        f'<input type="hidden" name="crm" value="{crm}"><label for="files">Your CSV files</label>'
        '<input id="files" type="file" name="files" accept=".csv" multiple required>'
        f'<p class="soft">GTM Stack compares each row with {NAMES[crm]} first and shows you what it would do. Nothing '
        "changes until you say yes twice.</p>"
        '<label for="dates">A date like 03/04/2026 means</label><select id="dates" name="dates">'
        '<option value="">Work it out for me</option><option value="mdy">March 4</option>'
        '<option value="dmy">3 April</option></select>'
        "<details><summary>More choices</summary>"
        '<label><input type="checkbox" name="details" value="yes"> Fill in empty emails and phone numbers of people '
        f"{NAMES[crm]} already has</label>"
        '<label for="currency">Currency of the deals, if your CRM does not say (such as USD)</label>'
        '<input id="currency" name="currency" type="text" autocomplete="off">'
        f"<p>Where the file and {NAMES[crm]} differ, {NAMES[crm]} is kept. Tick what the file may replace:</p>{ticks}"
        '</details><p><button class="go">Compare my files</button></p></form>')  # fmt: skip


def link(crm: str, name: str, words: str) -> str:
    return f'<a href="/load/file?crm={crm}&amp;name={name}">{words}</a>'


def found(crm: str, p: load_run.Plan) -> str:
    rows = ""
    for obj in wb.OBJECTS:
        n = {a: p.answers.get((obj, a), 0) for a in load.ANSWERS}
        if any(n.values()):
            cells = SAYS[obj], n["add"], n["fill"] + n["same"], n["check"], n["skip"]
            rows += f"<tr>{''.join(f'<td>{x}</td>' for x in cells)}</tr>"
    quiet = view.message(f"{p.quiet} row(s) that ask to be left alone are not loaded. If {NAMES[crm]} has those "
                         "people, mark them there by hand. The list of every row names them.",
                         bad=True) if p.quiet else ""  # fmt: skip
    left = (f"<p>Columns that are not loaded: {view.text(', '.join(p.unknown), view.WARNING)}</p>"
            if p.unknown else "")  # fmt: skip
    differ = (f"<p>{p.differences} value(s) differ from {NAMES[crm]} and stay as they are there: "
              f"{link(crm, load_run.DIFFERENT_CSV, 'see them')}.</p>" if p.differences else "")  # fmt: skip
    head = "".join(f"<th>{h}</th>" for h in ("Rows", "To add", "Already there", "Need your answer", "Not loaded"))
    return (f"<table><tr>{head}</tr>{rows}</table>{quiet}<p>{p.changes} field(s) of records already there would "
            f"change.</p>{differ}{left}<p>{link(crm, load_run.ROWS_CSV, 'Every row, and why')}</p>")  # fmt: skip


def card(crm: str, q: load_run.Question) -> str:
    """One row that may be a record the CRM has, beside each record it may be."""
    def press(answer: str, rid: str, words: str) -> str:
        picked = ' class="picked" aria-pressed="true"' if (q.said, q.crm_id) == (answer, rid) else ""
        return (f'<form method="post" action="/load/answer"><input type="hidden" name="id" value="{q.id}">'
                f'<input type="hidden" name="crm_id" value="{html.escape(rid)}"><button name="answer" '
                f'value="{answer}"{picked}>{words}</button></form>')  # fmt: skip

    near = "".join(f"<tr><td>{view.text(name)}</td><td>{view.text(says)}</td><td>{press('same', rid, 'Same one')}</td>"
                   "</tr>" for rid, name, says in q.near)  # fmt: skip
    return (f'<div class="card" id="q-{q.id}"><h3>{view.text(q.name)}</h3><p>Your file says: '
            f'{view.text(q.says)}</p><p class="soft">{view.text(q.why[:1].upper() + q.why[1:])}.</p><table><tr>'
            f"<th>In {NAMES[crm]}</th><th>What it says</th><th></th></tr>{near}</table>"
            f"{press('new', '', 'None of these: add it')}{press('', '', 'Not sure: leave it out')}</div>")  # fmt: skip


def outcome(crm: str, run_id: str, adds: Mapping[str, int], fixes: Mapping[str, int], cut: bool) -> str:
    """What the last load did, from the journal."""
    check = view.button("/load/check", "Check what happened", crm=crm, run=run_id)
    if cut:
        return view.message(f"The last load into {NAMES[crm]} was cut off before it finished. Check what it did before "
                            "anything else.", bad=True) + check  # fmt: skip
    counts = "".join(f"<tr><td>{word[:1].upper() + word[1:]}</td><td>{n}</td></tr>" for word, n in
                     [*((load_run.OUTCOMES[s], n) for s, n in adds.items()),
                      *((f"field {cleanup.OUTCOMES[s].removesuffix(', run --check')}", n) for s, n in fixes.items())])
    left = adds.get("planned", 0) + fixes.get("planned", 0)
    more = "<p>To go on, choose the same files again: what was added is left as it is.</p>" if left else ""
    look = view.message(f"{unsettled(adds, fixes)} change(s) need a look. If {NAMES[crm]} never answered, wait "
                        f"{wb.SETTLE_MINUTES} minutes, then check.", bad=True) + check  # fmt: skip
    rows = link(crm, load_run.RESULT_CSV, "What happened to each row")
    return (f"<table><tr><th>What happened</th><th>Number</th></tr>{counts}</table>{more}"
            f"{look if unsettled(adds, fixes) else ''}<p>{rows} and "
            f"{link(crm, load_run.ADDED_CSV, 'the new records')}</p>")  # fmt: skip


def confirm(crm: str, c: load_run.Confirmation) -> str:
    """The first of the approver's two screens. A long list is cut on the screen, and whole in its file."""
    body = f"<p>This changes {NAMES[crm]} account <b>{view.text(c.account)}</b>.</p>"
    if c.some:
        body += ("<h3>New records</h3><ul>" + "".join(f"<li>{view.text(x)}</li>" for x in c.some[:view.CELLS])
                 + f"</ul>{_cut(len(c.some))}<p>"
                 f"{link(crm, load_run.ADD_CSV, 'Every new record, in full')}</p>")  # fmt: skip
    if c.corrections:
        rows = "".join("<tr>" + "".join(f"<td>{view.text(x[k])}</td>" for k in ("name", "field", "before", "after"))
                       + "</tr>" for x in c.corrections[:view.CELLS])  # fmt: skip
        body += ("<h3>Values that change</h3><table><tr><th>Record</th><th>Detail</th><th>Now</th><th>After</th></tr>"
                 f"{rows}</table>{_cut(len(c.corrections))}<p>Both copies are saved on this computer: "
                 f"{link(crm, load_run.BEFORE_CSV, 'the records before')} and "
                 f"{link(crm, load_run.AFTER_CSV, 'the values after')}.</p>")  # fmt: skip
    return (f'<div class="step"><h2>Look over every change</h2>{body}'
            f'<form method="post" action="/load/approve" autocomplete="off"><input type="hidden" name="digest" '
            f'value="{c.digest}">{view._field("name", "If you have read this and may approve it, type your full name")}'
            '<p class="soft">Only the person your business named can go on. This records who said yes. It does not '
            f'prove who is typing.</p><button class="go">Go on</button></form>{STOP}</div>')  # fmt: skip


def _cut(n: int) -> str:
    return f"<p>And {n - view.CELLS} more, all in the list below.</p>" if n > view.CELLS else ""


def sure(crm: str, c: load_run.Confirmation) -> str:
    """The second: what it does, and the words to type."""
    lines = "".join(f"<li>{view.text(line, view.WARNING)}</li>" for line in c.warning)
    does = [f"add {sum(c.adds.values())} record(s)"] * bool(c.adds)
    does += [f"change {len(c.corrections)} value(s)"] * bool(c.corrections)
    return (f'<div class="step"><h2>Are you sure?</h2><ul>{lines}</ul><p><b>Nothing has changed yet.</b></p>'
            f'<form method="post" action="/load/go" autocomplete="off"><input type="hidden" name="digest" '
            f'value="{c.digest}">{view._field("phrase", f"To go ahead, type {html.escape(c.phrase)}")}<p>'
            f'<button class="danger">{desk.listed(does).capitalize()} in {NAMES[crm]}</button></p></form>{STOP}</div>')
