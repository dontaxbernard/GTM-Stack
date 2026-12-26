"""The page's screen for who stopped ordering or orders less (`page.py`): `make slipping` with buttons.

    /slipping          choose the invoice file; then how many customers are slipping, and how much they were billed
    /slipping/files    the files chosen
    /slipping/again    read the same files again, after saying what a date means or that the business was closed
    /slipping/list     the whole list as a page, to read or print
    /slipping/csv      the whole list as a file

It only reads the files, and needs no CRM. The copy it is given is deleted once the list is
made, or when the page closes.
"""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from gtm_stack import crm_writeback as wb
from gtm_stack.cli import page_view as view
from gtm_stack.cli import slipping as command
from gtm_stack.cli.page_work import Work
from gtm_stack.crm import csv_files
from gtm_stack.data import briefs, lifecycle
from gtm_stack.revenue import invoices, slipping

KINDS = {command.NAMES[k]: about for k, about in (
    (slipping.STOPPED, "billed in the 12 months up to their last order"),
    (slipping.LESS, "less than a year earlier, over their last 3 to 6 months"))}  # fmt: skip
REFUSED = "slipping: refused: "
RULES = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
# What the command says to type, as what to do here.
HERE = (("; add it, or add --allow-gap if the business was closed", ". Choose the files again with that one, or say "
         "below that you were closed"),
        ("; name them with --column date=... and --column amount=...", ". Use the Sales by Customer Detail report"),
        ("; name it with --column customer=...", ". Use the Sales by Customer Detail report"),
        ("; name it with --column number=...", "; export it with the invoice number"),
        ("; add --dates mdy or --dates dmy", ". Say below what such a date means"),
        (", or name its columns with --column", ""))  # fmt: skip


def plain(said: str) -> str:
    for old, new in HERE:
        said = said.replace(old, new)
    return said


@dataclass
class Slips:
    work: Work
    folder: Path | None = None  # the files chosen last, until a list was made from them

    # --- what it knows ---

    def made(self) -> Path | None:
        """The folder of the last list, when it is this business's."""
        folder = self.work.out / command.FOLDER
        if not all((folder / n).is_file() for n in (command.LIST, command.PAGE)):
            return None
        try:
            briefs.ready(self.work.out)
            briefs.bind(self.work.out, self.work.tenant)
        except lifecycle.LifecycleError:
            return None
        return folder

    def whole(self) -> tuple[bytes, Mapping[str, str]] | None:
        """The list as a page. It loads nothing and runs nothing; its own style is the one thing it may use."""
        folder = self.made()
        if folder is None:
            return None
        page = plain((folder / command.PAGE).read_text(encoding="utf-8"))
        return page.encode(), {"Content-Type": "text/html; charset=utf-8", "Content-Security-Policy": RULES}

    # --- what it does ---

    def choose(self, folder: Path, given: Mapping[str, str]) -> None:
        self.forget()
        self.folder = folder
        self.read(given)

    def read(self, given: Mapping[str, str]) -> None:
        if self.folder is None:
            raise wb.WritebackError("choose your invoice file first")
        w, dates = self.work, given.get("dates", "")
        args = ["--tenant", w.tenant, "--out", str(w.out), "--files", str(self.folder)]
        args += ["--dates", dates] if dates in csv_files.ORDERS else []
        args += ["--allow-gap"] if given.get("closed") == "yes" else []

        def run() -> str:
            w.log.clear()
            if command.main(args, say=w.log.append) != 0:
                raise wb.WritebackError(f"no list was made: {plain(w.log[-1].removeprefix(REFUSED))}")
            self.forget()
            warned = [plain(x.split("WARNING: ", 1)[1]) for x in w.log if "WARNING: " in x]
            return ". ".join(["Your invoices were read, and the list is ready", *(f"Please check: {x}" for x in warned)]
                             )  # fmt: skip

        w._go("Reading your invoices", run)

    def forget(self) -> None:
        """Delete the copy of the files."""
        if self.folder is not None:
            lifecycle.delete_folder(self.folder)
            self.folder = None

    # --- what it shows ---

    def screen(self) -> str:
        return self._again() + self._found() + _choose()

    def _again(self) -> str:
        if self.folder is None:
            return ""
        return ('<div class="step"><h2>Read the same files again</h2><form method="post" action="/slipping/again">'
                f'{_dates("again")}<p><label><input type="checkbox" name="closed" value="yes"> We were closed when '
                'nobody was billed</label></p><button class="go">Read them again</button></form></div>')  # fmt: skip

    def _found(self) -> str:
        folder = self.made()
        if folder is None:
            return ""
        with (folder / command.LIST).open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        when = datetime.fromtimestamp((folder / command.LIST).stat().st_mtime).strftime("%B %d, %Y at %I:%M %p")
        tiles = ""
        for kind, about in KINDS.items():
            mine = [r for r in rows if r["What Happened"] == kind and not r["Check First"]]
            sums: Counter[str] = Counter()
            for r in mine:
                sums[r["Currency"]] += round(float(r["Amount"]) * 100)
            tiles += (f'<div class="tile found">{kind}<b>{len(mine):,}</b><span>'
                      f'{view.text(f"{command.money(sums)} {about}") if mine else ""}</span></div>')  # fmt: skip
        check = sum(bool(r["Check First"]) for r in rows)
        tiles += f'<div class="tile">Check first<b>{check:,}</b><span>in neither amount</span></div>'
        return (f'<div class="step"><h2>Customers who are slipping</h2><p class="soft">Made on {when}.</p>'
                f'<div class="tiles">{tiles}</div><p><a class="button" href="/slipping/list" target="_blank">See the '
                'list</a><a class="button" href="/slipping/csv">Download it</a></p><p class="soft">Every amount is '
                "added up from your invoices. None of it is money sure to come back. The list doesn't know who asked "
                "not to be called, so look that up first.</p></div>")  # fmt: skip


def _dates(which: str) -> str:
    return (f'<label for="dates-{which}">A date like 03/04/2026 means</label><select id="dates-{which}" name="dates">'
            '<option value="">Work it out for me</option><option value="mdy">March 4</option>'
            '<option value="dmy">3 April</option></select>')  # fmt: skip


def _choose() -> str:
    return (
        '<div class="step"><h2>Who stopped ordering?</h2><p>Give it your invoices, and it lists the customers who '
        "stopped ordering or order less than they did, with what they were billed.</p>"
        "<details open><summary>Get the file from QuickBooks</summary><ol><li>In QuickBooks Online, open <b>Reports</b>"
        " and find <b>Sales by Customer Detail</b>.</li><li>Set the dates to the last three years, up to today.</li>"
        "<li>Choose <b>Export to Excel</b>. Use the file as it is, with no need to open it.</li></ol>"
        "<p>QuickBooks Desktop has the same report: choose <b>Excel</b>, then <b>Create New Worksheet</b>, and save it."
        " Another system works too, with a list that has the customer, the date and the amount of each invoice.</p>"
        '</details><form method="post" action="/slipping/files" enctype="multipart/form-data" autocomplete="off">'
        '<label for="files">Your invoice file (Excel or CSV)</label><input id="files" type="file" name="files" '
        f'accept="{",".join(invoices.READ)}" multiple required><p class="soft">It stays on this computer, and the copy '
        f"GTM Stack reads is deleted once the list is made. This only reads.</p>{_dates('new')}"
        '<p><button class="go">Find who is slipping</button></p></form></div>')  # fmt: skip
