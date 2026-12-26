"""`make page TENANT=<t>`: the buttons over the commands, as a page in the browser of the computer it runs on.

It reads the customers in (HubSpot, Salesforce or CSV files), shows what was found, takes an answer to each possible
duplicate and missing detail, and, where cleaning is turned on, gets the cleanup ready, asks the manager
(`page_review`), and carries it out once they approved it and a person confirmed it twice. Each button runs the same
code as its command (`page_work`). `make page-launcher TENANT=<t> TO=~/Desktop/GTM-Stack.command` writes a
file to double-click instead.

Who can reach it: it listens on 127.0.0.1 only, and answers only the browser that opened its one-time link. A request
must name this address (so another site can't point its own name here), and one that changes anything must come from
this page. The page never saves a pasted key (`page_regular` says what the regular check keeps). It stops when
closed, or after an idle hour, but not while it is working.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hmac
import os
import re
import secrets
import shlex
import sqlite3
import sys
import threading
import unicodedata
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from gtm_stack import connections as ig
from gtm_stack import crm_writeback as wb
from gtm_stack.cli import (
    campaign_metrics,
    page_load,
    page_regular,
    page_results,
    page_review,
    regular_check,
    regular_state,
)
from gtm_stack.cli import page_view as view
from gtm_stack.cli.page_work import KEYS, NAMES, Work, plain, ready
from gtm_stack.crm_writeback import cleanup, csv_desk, desk, load_run, worklist
from gtm_stack.data import warehouse
from gtm_stack.email_sending import MailError
from gtm_stack.quality import review_lists
from gtm_stack.revenue import listed

ROOT = Path(__file__).resolve().parents[3]
HOST = "127.0.0.1"
COOKIE = "gtm_page"
IDLE_S = 3600.0
CLOSING_S = 2.0  # the last page still has its style sheet to fetch
FORM_BYTES = 64_000
# shortcut: one upload, all its files, is held in memory; write it out as it arrives if a business has larger exports.
FILES_BYTES = 200_000_000
PER_PAGE = 20  # duplicates, or details, on one screen
FILES = (review_lists.FIXES, worklist.MERGES, worklist.FIXES, cleanup.BEFORE_CSV, cleanup.AFTER_CSV, cleanup.RESULT_CSV,
         cleanup.LIVE_CSV, csv_desk.LOOK, csv_desk.ALIKE, desk.PLANNED)  # fmt: skip
HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; form-action 'self'; base-uri 'none'; "
                               "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
    "Cross-Origin-Resource-Policy": "same-origin",
}  # fmt: skip


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)


class Refused(Exception):
    """A request the page doesn't take: the status, and what to tell the person."""

    def __init__(self, status: int, said: str) -> None:
        super().__init__(said)
        self.status = status


class App:
    """The page's answer to each request (`handle`), apart from the sockets, so tests can drive it."""

    def __init__(self, work: Work) -> None:
        self.work, self.clock, self.loads = work, work.clock, page_load.Loads(work)
        self.origin = ""  # http://127.0.0.1:<port>, once it listens
        self.link, self.cookie = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.lock = threading.Lock()
        self.used, self.closed_at = self.clock(), float("inf")
        self.approved: tuple[str, str, str] | None = None  # run, what was shown, the name typed for it
        self.get: dict[str, Callable[[Mapping[str, str]], Reply]] = {
            "/start": self._start, "/": self._home, "/confirm": self._confirm, "/sure": self._sure,
            "/style.css": lambda _: Reply(200, view.CSS.encode(), {"Content-Type": "text/css; charset=utf-8"}),
            "/load": self._load, "/load/confirm": self._load_confirm, "/load/sure": self._load_sure,
            "/load/file": self._load_file, "/copy": self._copy, "/review/request": self._review_request,
            "/review/here": self._review_here, "/approvals": self._approvals, "/approvals/file": self._approvals_file,
            "/results": self._results, "/results/list": self._results_list, "/regular": self._regular,
            **{f"/file/{n}": self._download(n) for n in FILES}}  # fmt: skip
        self.post: dict[str, Callable[[Mapping[str, str]], Reply]] = {
            "/read": self._read, "/answer": self._answer, "/answer-all": self._answer_all, "/key": self._key,
            "/plan": self._plan,
            "/approve": self._approve, "/clean": self._clean, "/check": self._check, "/close": self._close,
            "/go-on": self._go_on, "/review/ask": self._review_ask, "/review/answer": self._review_answer,
            "/load/answer": self._load_answer, "/load/again": self._load_again, "/load/approve": self._load_approve,
            "/load/go": self._load_go, "/load/check": self._load_check,
            "/results/look": self._results_look, "/regular/save": self._regular_save,
            "/regular/off": self._regular_off, "/regular/again": self._regular_again}  # fmt: skip

    def done(self) -> bool:
        """Whether to stop: closed, or idle for an hour, but never while something is going on."""
        now = self.clock()
        return not self.work.running() and (now - self.closed_at > CLOSING_S or now - self.used > IDLE_S)

    # --- who is asking ---

    def handle(self, method: str, target: str, headers: Mapping[str, str], body: bytes) -> Reply:
        """The answer to one request. `headers` has lower-case names."""
        back = '<p><a class="button" href="/">Back to the page</a></p>'
        try:
            with self.lock:
                return self._route(method, target, headers, body)
        except Refused as err:
            return _page(err.status, "Not done", view.message(str(err), bad=True) + back, close=False)
        except wb.WritebackError as err:
            said = f"Not done: {plain(str(err))}. Nothing in your CRM changed, and your saved answers are safe."
            return _page(409, "Not done", view.message(said, bad=True) + back, close=False)
        except (OSError, sqlite3.Error, csv.Error) as err:
            said = f"A file could not be read or saved ({type(err).__name__}). Your saved answers were not changed."
            return _page(500, "Problem", view.message(said, bad=True) + back, close=False)
        except warehouse.MigrationError:
            said = "Your saved data was made by another version of GTM Stack. Nothing changed: open it with that one."
            return _page(500, "Problem", view.message(said, bad=True) + back, close=False)

    def check(self, method: str, target: str, headers: Mapping[str, str]) -> tuple[str, dict[str, str]]:
        """The path and query, if this browser may ask it; else `Refused`."""
        if headers.get("host") != urlsplit(self.origin).netloc:
            raise Refused(403, "This page only answers on this computer.")
        try:
            url = urlsplit(target)
            query = dict(parse_qsl(url.query, max_num_fields=20))
        except ValueError:
            raise Refused(400, "That address can't be read.") from None
        if url.scheme or url.netloc:
            raise Refused(400, "That address can't be read.")
        if url.path == "/start" and method == "GET":
            return url.path, query
        given = [v for part in headers.get("cookie", "").split(";") for k, _, v in [part.strip().partition("=")]
                 if k == COOKIE]  # fmt: skip
        if not any(_same(v, self.cookie) for v in given):
            raise Refused(403, "This page belongs to another window. Open GTM Stack again to get a new one.")
        if method == "POST" and headers.get("origin") != self.origin:
            raise Refused(403, "That button was not pressed on this page.")
        return url.path, query

    def _route(self, method: str, target: str, headers: Mapping[str, str], body: bytes) -> Reply:
        path, query = self.check(method, target, headers)
        self.used = self.clock()
        if method == "GET" and path in self.get:
            return self.get[path](query)
        if method != "POST" or path not in (*self.post, *UPLOADS):
            raise Refused(404, "There is no such page.")
        if self.work.running():
            raise Refused(409, "GTM Stack is still working. Wait for that to finish.")
        if path != "/close" and regular_state.running(self.work.out, self.work.tenant):
            raise Refused(409, "The regular check is at work on these lists. Try again in a few minutes.")
        if path in UPLOADS:
            fields, folder = self._saved(headers.get("content-type", ""), body)
            return (self._files if path == "/files" else self._load_files)(fields, folder)
        return self.post[path](_form(headers.get("content-type", ""), body))

    def _start(self, query: Mapping[str, str]) -> Reply:
        if not self.link or not _same(query.get("key", ""), self.link):
            raise Refused(403, "This link was already used. Open GTM Stack again to get a new one.")
        self.link = ""
        return Reply(303, b"", {"Location": "/", "Set-Cookie": f"{COOKIE}={self.cookie}; HttpOnly; SameSite=Strict; "
                                                               "Path=/"})  # fmt: skip

    # --- what it shows ---

    def _working(self) -> Reply | None:
        """What is going on, while something is."""
        w = self.work
        if w.job is None or not w.running():
            return None
        at = w.progress()
        far = f" {at[0]} of {at[1]} changes done." if at else ""
        return _page(200, "Working", f'<div class="step"><h2>{w.job.doing}</h2><p>This can take a few minutes.'
                     f"{far} {int(self.clock() - w.job.started)} seconds so far. Keep this computer awake."
                     f"</p>{view.message(w.job.note, bad=False)}</div>",
                     refresh=True, close=False)  # fmt: skip

    def _said(self) -> str:
        """What the last thing had to say, once."""
        said, self.work.said = view.message(self.work.said, bad=self.work.bad), ""
        return said

    def _home(self, query: Mapping[str, str]) -> Reply:
        if busy := self._working():
            return busy
        w, said = self.work, self._said()
        crm, chosen = w.current(), query.get("from", w.retry)
        source = view.source(chosen, {c: all(w.env.get(k) for k in names) for c, names in KEYS.items()},
                             cleaning=bool(w.keys(chosen)[0]), end_follow_ups=w.leaves_out)  # fmt: skip
        more, spoiled = [], ""
        if crm:
            try:
                more = self._steps(crm, query)
            except (wb.WritebackError, OSError, sqlite3.Error, csv.Error, UnicodeError, KeyError) as err:
                why = f" ({plain(str(err))})" if isinstance(err, wb.WritebackError) else ""
                spoiled = view.message(f"The last lists can't be read{why}. Bring your customers in again to make new "
                                       "ones. The old lists are kept.", bad=True)  # fmt: skip
        steps = [("Bring in your customers", source, not more or bool(chosen)), *more]
        into = "".join(f'<a class="button" href="/load?crm={c}">Load files into {NAMES[c]}</a>'
                       for c in self.loads.choices())  # fmt: skip
        trail = ('<div class="step"><p>Every change, with who approved it and when.</p><a class="button" '
                 'href="/approvals">Who approved what</a></div>') if crm in wb.ADAPTERS and w.connection(crm) else ""
        worth = ('<div class="step"><p>What was cleaned, and the deals it found.</p><a class="button" href="/results">'
                 "See the results</a></div>") if crm else ""  # fmt: skip
        return _page(200, "GTM Stack", said + spoiled + _numbered(steps) + worth
                     + (f'<div class="step"><p>Have a list that belongs in your CRM?</p>{into}</div>' if into else "")
                     + self._regular_box(crm) + trail)

    def _steps(self, crm: str, query: Mapping[str, str]) -> list[tuple[str, str, bool]]:
        w, last, (names, key) = self.work, self.work.last(crm), self.work.keys(crm)
        files = crm == csv_desk.CRM
        if files:  # cleaning files needs no key and no one to turn it on
            key = True
        if files and last and (last.newer or last.open):
            return [("Clean", view.clean_files(self._copies(crm, last.run_id)), True)]
        if last and (last.open or last.newer):
            why = ("Or leave those, for example when you changed your mind about one: read your CRM in again and start "
                   "a new round." if last.rest else "Your CRM has changed since these lists were made. Read it in "
                   "again to see it as it is now and start the next round.")
            again = "" if last.open else (
                f'<p class="note">{why}</p><p><a class="button" href="/?from={crm}">Read {NAMES[crm]} again</a>'
                "</p>")  # fmt: skip
            return [("Clean", view.result(crm, last, key=key, asked=names) + again, True)]
        asked = worklist.proposals(w.folder(crm))
        pairs, details = [p for p in asked if p.kind == "merge"], [p for p in asked if p.kind != "merge"]
        tables = w.tables(crm)
        with (w.out / "crm" / crm / review_lists.FIXES).open(encoding="utf-8-sig", newline="") as f:
            fixes = list(csv.DictReader(f))
        made = datetime.fromtimestamp((w.folder(crm) / worklist.MADE).stat().st_mtime)
        found = view.found(crm, made.strftime("%B %d, %Y at %I:%M %p"), {t: len(x) for t, x in tables.items()},
                           len(pairs), fixes, worklist.left_out(w.folder(crm)))  # fmt: skip
        if files and (alike := csv_desk.look_alikes(w.folder(crm))):
            found += view.look_alikes(alike)
        still = any(not p.decision for p in pairs)  # the first step with something left to do is the open one
        out = [("What we found", found, not asked),
               (f"Check the duplicates ({_answered(pairs)})",
                self._cards(pairs, {a["account_id"]: a for a in tables["accounts"]}, query),
                "page" in query or (still and "details" not in query))]  # fmt: skip
        if details:
            out.append((f"Fill in details ({_answered(details)})", self._details(details, query), "details" in query))
        done = "" if not last or w.ready else (
            view.clean_files(self._copies(crm, last.run_id), old=last.run_id) if files else
            view.result(crm, last, key=key, asked=names))  # fmt: skip
        return [*out, ("Clean", self._last_step(crm, asked, names, here=key) + done, w.ready is not None or not still)]

    def _cards(self, pairs: Sequence[worklist.Proposal], accounts: Mapping[str, Mapping[str, Any]],
               query: Mapping[str, str]) -> str:  # fmt: skip
        every = view.groups(pairs)
        if not every:
            return "<p>No duplicates were found.</p>"
        at, pages = _at(query.get("page", ""), [all(p.decision for p in g) for g in every])
        cards = ""
        for g in every[(at - 1) * PER_PAGE:at * PER_PAGE]:
            note = ('<p class="note">These records overlap. If you say yes to more than one, they all end up as one '
                    "record.</p>") if len(g) > 1 else ""  # fmt: skip
            inside = "".join(view.pair(p, accounts.get(p.record_id, {}), accounts.get(p.merge_record_id, {}))
                             for p in g)  # fmt: skip
            cards += f'<div class="card"><h3>{view.text(g[0].name)}</h3>{note}{inside}</div>'
        return ("<p>Each answer is saved as you click, so you can stop and come back. Nothing is changed "
                f"yet. A pair with no answer, or Not sure, is never merged.</p>{cards}"
                f"{_turn('page', at, pages)}")  # fmt: skip

    def _details(self, details: Sequence[worklist.Proposal], query: Mapping[str, str]) -> str:
        at, pages = _at(query.get("details", ""), [bool(p.decision) for p in details])
        cards = "".join(view.detail(p) for p in details[(at - 1) * PER_PAGE:at * PER_PAGE])
        return ("<p>Type the right value, or leave it. A value is only changed when you say so, and nothing changes in "
                f'your CRM yet. <a href="/file/{worklist.FIXES}">Download the list</a>.</p>'
                f"{view.in_bulk(ready(details))}{cards}{_turn('details', at, pages)}")  # fmt: skip

    def _last_step(self, crm: str, asked: Sequence[worklist.Proposal], names: Mapping[str, str], *, here: bool) -> str:
        yes = sum(p.decision == "yes" for p in asked)
        kept = (f"<p>You said yes to {yes} change{'s' * (yes != 1)}. Your answers are saved on this computer: "
                f'<a href="/file/{worklist.MERGES}">download the list of duplicates</a>.</p>')  # fmt: skip
        if not names and not here:
            why = f"Cleaning {NAMES[crm]} is not turned on yet. Ask the person who set up GTM Stack."
            return f'{kept}<p class="note">{why} Nothing is changed for you.</p>'
        if not here:
            return kept + view.key_box(crm, names)
        if not yes:
            return kept + "<p>Say yes to at least one change first.</p>"
        r = self.work.asked(crm)
        if crm == csv_desk.CRM:
            go = '<p><a class="button" href="/confirm">Look over every change</a></p>' if self.work.ready else ""
            return (f"{kept}<p>GTM Stack makes a clean copy of each file. Your own files are never changed.</p>{go}"
                    f"{view.button('/plan', 'Make them again' if go else 'Make clean copies')}")  # fmt: skip
        if self.work.ready:
            again = "" if r is None else " Your manager is then asked again."
            return (f"{kept}{page_review.step(self.work, crm, r)}<details><summary>Get it ready again</summary><p>Do "
                    f"this when you changed an answer.{again}</p>{view.button('/plan', 'Get it ready again')}</details>"
                    f"<details><summary>Use another key</summary>{view.key_box(crm, names)}</details>")  # fmt: skip
        return (f"{kept}<p>First, GTM Stack saves a copy of every record that would change. Nothing in {NAMES[crm]} "
                f"changes yet.</p>{view.button('/plan', 'Get it ready')}"
                f"<details><summary>Use another key</summary>{view.key_box(crm, names)}</details>")  # fmt: skip

    def _confirm(self, query: Mapping[str, str]) -> Reply:
        r, c, after = self._question()
        copies = self._copies(r.crm, r.run_id) if r.crm == csv_desk.CRM else {}
        return _page(200, "Look over every change", view.confirm(r, c, after, copies))

    def _sure(self, query: Mapping[str, str]) -> Reply:
        r, c, _ = self._question()
        if self.approved is None or self.approved[:2] != (r.run_id, c.digest):
            return Reply(303, b"", {"Location": "/confirm"})
        return _page(200, "Are you sure?", view.sure(r, c))

    def _question(self) -> tuple[Any, desk.Confirmation, list[dict[str, object]]]:
        if self.work.running():
            raise Refused(409, "GTM Stack is still working. Wait for that to finish.")
        return self.work.question()

    def _copies(self, crm: str, run_id: str) -> dict[str, list[str]]:
        """The names of the files a cleanup of files left, by the folder they are in."""
        run = self.work.folder(crm) / "runs" / run_id
        return {f: sorted(p.name for p in (run / f).iterdir()) if (run / f).is_dir() else []
                for f in (csv_desk.CLEAN, csv_desk.DRAFT, csv_desk.TAKEN, csv_desk.BEFORE)}  # fmt: skip

    def _copy(self, query: Mapping[str, str]) -> Reply:
        """One of those files. Only a name that is in its folder is ever opened."""
        w, crm = self.work, csv_desk.CRM
        last = w.last(crm)
        run = w.ready.run_id if w.ready else last.run_id if last else ""
        folder, name = query.get("in", ""), query.get("name", "")
        if w.current() != crm or not run or name not in self._copies(crm, run).get(folder, []):
            raise Refused(404, "That file is not there yet.")
        return _file((w.folder(crm) / "runs" / run / folder / name).read_bytes(), name)

    def _download(self, name: str) -> Callable[[Mapping[str, str]], Reply]:
        def send(query: Mapping[str, str]) -> Reply:
            w = self.work
            crm = w.current()
            if crm is None:
                raise Refused(404, "There is no list yet. Bring in your customers first.")
            last = w.last(crm)
            run = w.ready.run_id if w.ready else last.run_id if last else ""
            path = {review_lists.FIXES: w.out / "crm" / crm / name, worklist.MERGES: w.folder(crm) / name,
                    worklist.FIXES: w.folder(crm) / name,
                    csv_desk.ALIKE: w.folder(crm) / name}.get(name, w.folder(crm) / "runs" / run / name)  # fmt: skip
            if not path.is_file():
                raise Refused(404, "That file is not there yet.")
            return _file(path.read_bytes(), name)

        return send

    # --- the buttons ---

    def _close(self, form: Mapping[str, str]) -> Reply:
        self.closed_at = self.clock()
        return _page(200, "Closed", view.message("GTM Stack is closed. Your answers are saved. You can close this "
                                                 "window.", bad=False), close=False)  # fmt: skip

    def _crm(self) -> str:
        crm = self.work.current()
        if crm is None:
            raise Refused(400, "Bring in your customers first.")
        return crm

    def _answer(self, form: Mapping[str, str]) -> Reply:
        crm, which = self._crm(), form.get("id", "")
        if form.get("answer") not in ("yes", "no", "not sure", "swap", "guess"):
            raise Refused(400, "That answer can't be read.")
        self.work.say(crm, which, form.get("seen", ""), form["answer"], form.get("change_to"))
        asked = worklist.proposals(self.work.folder(crm))
        mine = next(p for p in asked if p.id == which)
        kind = "page" if mine.kind == "merge" else "details"
        rows = [[p] for p in asked if p.kind == mine.kind]
        rows = view.groups([p for r in rows for p in r]) if kind == "page" else rows
        # On to the next question with no answer, else stay at this one.
        flat = [(i // PER_PAGE + 1, p) for i, g in enumerate(rows) for p in g]
        here = next(i for i, (_, p) in enumerate(flat) if p.id == which)
        order = flat[here:] + flat[:here]
        at, on = order[0] if form["answer"] == "swap" else next((x for x in order if not x[1].decision), order[0])
        return Reply(303, b"", {"Location": f"/?{kind}={at}#{view.anchor(on)}"})

    def _answer_all(self, form: Mapping[str, str]) -> Reply:
        if form.get("answer") not in ("yes", "no"):
            raise Refused(400, "That answer can't be read.")
        n = self.work.say_all(self._crm(), form.get("field", ""), form["answer"], form.get("seen", ""))
        self.work.said, self.work.bad = f"Saved: {form['answer']} to {n} of {form['field']}.", False
        return Reply(303, b"", {"Location": "/?details=1"})

    def _key(self, form: Mapping[str, str]) -> Reply:
        crm = form.get("load", "")  # the CRM files are loaded into, else the one being cleaned
        names, _ = self.work.keys(crm or self._crm())
        given = {name: form.get(k, "").strip() for k, name in names.items()}
        if not given or not all(given.values()):
            raise Refused(400, "Paste the key first.")
        self.work.env.update(given)
        self.work.said, self.work.bad = "The key is held until you close this page.", False
        return Reply(303, b"", {"Location": f"/load?crm={crm}"}) if crm else HOME

    def _read(self, form: Mapping[str, str]) -> Reply:
        if form.get("crm") not in KEYS:
            raise Refused(400, "Choose HubSpot, Salesforce or a file.")
        self.work.read(form["crm"], form)
        return HOME

    def _plan(self, form: Mapping[str, str]) -> Reply:
        self.work.get_ready(self._crm())
        return HOME

    def _approve(self, form: Mapping[str, str]) -> Reply:
        r, c, _ = self.work.question()
        if not _same(form.get("digest", ""), c.digest):
            raise Refused(409, "This is not the list you were shown. Look it over again.")
        c.check_name(form.get("name", ""))
        self.approved = r.run_id, c.digest, form["name"]
        return Reply(303, b"", {"Location": "/sure"})

    def _clean(self, form: Mapping[str, str]) -> Reply:
        r, c, _ = self.work.question()
        if self.approved is None or self.approved[:2] != (r.run_id, form.get("digest")) or c.digest != form["digest"]:
            raise Refused(409, "This is not what the approver was shown. Nothing changed. Look it over again.")
        c.check_phrase(form.get("phrase", ""))
        (_, digest, name), self.approved = self.approved, None
        self.work.clean(r.crm, r.run_id, name=name, phrase=form["phrase"], digest=digest)
        return HOME

    def _check(self, form: Mapping[str, str]) -> Reply:
        crm = self._crm()
        last = self.work.last(crm)
        if last is None or form.get("run") != last.run_id:
            raise Refused(400, "There is no such cleanup to check.")
        if not self.work.keys(crm)[1]:
            raise Refused(400, "Checking reads your CRM, so it needs the cleaning key. Read your CRM in again first.")
        self.work.settle(crm, last.run_id)
        return HOME

    def _go_on(self, form: Mapping[str, str]) -> Reply:
        crm = self._crm()
        last = self.work.last(crm)
        if last is None or form.get("run") != last.run_id or not last.rest:
            raise Refused(400, "There is no such cleanup to go on with.")
        if not self.work.keys(crm)[1]:
            raise Refused(400, "Going on needs the cleaning key. Paste it first.")
        self.approved = None  # both screens again, whatever was read before
        self.work.go_on(crm, last.run_id)
        return Reply(303, b"", {"Location": "/confirm"})

    # --- the manager's yes ---

    def _review_ask(self, form: Mapping[str, str]) -> Reply:
        self.work.ask(self._cleans(), form.get("by", ""))
        return HOME

    def _review_answer(self, form: Mapping[str, str]) -> Reply:
        self.work.hear(self._cleans(), form.get("answer", ""))
        return HOME

    def _cleans(self) -> str:
        crm = self._crm()
        if crm not in wb.ADAPTERS:
            raise Refused(400, "Cleaning files makes copies and changes none of yours, so no manager is asked.")
        return crm

    def _request(self) -> Path:
        path = page_review.request(self.work, self._cleans())
        if path is None:
            raise Refused(404, "No request is waiting for an answer. Make one first.")
        return path

    def _review_request(self, query: Mapping[str, str]) -> Reply:
        path = self._request()
        return Reply(200, path.read_bytes(), {
            "Content-Type": "text/html; charset=utf-8",
            "Content-Disposition": f'attachment; filename="{page_review.file_name(self.work, self._cleans())}"'})

    def _review_here(self, query: Mapping[str, str]) -> Reply:
        return Reply(200, *page_review.here(self._request()))

    def _approvals(self, query: Mapping[str, str]) -> Reply:
        _, rows = self.work.trail(self._cleans())
        return _page(200, "Who approved what", '<p><a href="/">Back to the first page</a></p>'
                     f'<div class="step">{page_review.approvals(rows)}</div>')  # fmt: skip

    def _approvals_file(self, query: Mapping[str, str]) -> Reply:
        path, _ = self.work.trail(self._cleans())
        return _file(path.read_bytes(), path.name)

    # --- the regular check ---

    def _regular_box(self, crm: str | None) -> str:
        """The way to it, and what is wrong with it if something is."""
        if not crm:
            return ""
        w, bad = self.work, ""
        try:
            for name in NAMES:
                folder = regular_state.home(w.out, w.tenant, name)
                if s := regular_state.schedule(folder):
                    now = datetime.now(UTC)
                    bad += view.message(regular_check.trouble(s, regular_state.state(folder), now), bad=True)
        except regular_state.Failed as err:
            bad = view.message(f"{err}.", bad=True)
        return (f'<div class="step">{bad}<p>Have GTM Stack look for new problems by itself.</p>'
                f'<a class="button" href="/regular?crm={crm}">Regular check</a></div>')  # fmt: skip

    def _regular_crm(self, given: Mapping[str, str]) -> str:
        crm = given.get("crm") or self._crm()
        if crm not in NAMES:
            raise Refused(400, "Choose HubSpot, Salesforce or a file.")
        return crm

    def _regular(self, query: Mapping[str, str]) -> Reply:
        if busy := self._working():
            return busy
        crm = self._regular_crm(query)
        try:
            shown = page_regular.screen(self.work, crm)
        except regular_state.Failed as err:  # damaged: turning it off and setting it up again puts it right
            shown = (view.message(f"{err}.", bad=True)
                     + view.button("/regular/off", "Turn it off", crm=crm))  # fmt: skip
        return _page(200, "Regular check", '<p class="screen"><a href="/">Back to the first page</a></p>' + self._said()
                     + shown)  # fmt: skip

    def _regular_save(self, form: Mapping[str, str]) -> Reply:
        crm = self._regular_crm(form)
        try:
            self.work.said, self.work.bad = page_regular.save(self.work, crm, form), False
        except (regular_state.Failed, MailError) as err:
            raise Refused(400, f"Not saved: {err}.") from None
        return Reply(303, b"", {"Location": f"/regular?crm={crm}"})

    def _regular_off(self, form: Mapping[str, str]) -> Reply:
        crm = self._regular_crm(form)
        self.work.said, self.work.bad = page_regular.off(self.work, crm), False
        return Reply(303, b"", {"Location": f"/regular?crm={crm}"})

    def _regular_again(self, form: Mapping[str, str]) -> Reply:
        crm, w = self._regular_crm(form), self.work

        def run() -> str:
            log: list[str] = []
            if regular_check.start_over(w, crm, log.append, datetime.now(UTC)):
                raise wb.WritebackError(log[-1].removeprefix("crm-watch: REFUSED: "))
            return "Today is the new starting point"

        w._go("Starting again from today", run)
        return Reply(303, b"", {"Location": f"/regular?crm={crm}"})

    # --- the results ---

    def _results(self, query: Mapping[str, str]) -> Reply:
        if busy := self._working():
            return busy
        w = self.work
        every = w.results()
        return _page(200, "Results", '<p class="screen"><a href="/">Back to the first page</a></p>' + self._said()
                     + page_results.screen(every, [t.crm for t in every if w.was_read(t.crm)]))  # fmt: skip

    def _results_look(self, form: Mapping[str, str]) -> Reply:
        crm = form.get("crm", "")
        if crm not in NAMES or not self.work.was_read(crm):
            raise Refused(400, "Bring in your customers first.")
        self.work.look(crm)
        return Reply(303, b"", {"Location": "/results"})

    def _results_list(self, query: Mapping[str, str]) -> Reply:
        crm = query.get("crm", "")
        path = self.work.out / "crm" / crm / listed.CALL_LIST
        if crm not in NAMES or not path.is_file():
            raise Refused(404, "There is no list yet. Look for deals first.")
        return _file(path.read_bytes(), path.name)

    def _saved(self, content_type: str, body: bytes) -> tuple[dict[str, str], Path]:
        """What was typed beside the files, and the folder they are saved in."""
        fields, files = parts(content_type, body)
        if not files:
            raise Refused(400, "Choose at least one CSV file.")
        if bad := next((n for n in files if not n.lower().endswith(".csv")), None):
            raise Refused(400, f"{bad} is not a CSV file. Open it in your spreadsheet and save it as CSV first.")
        # A new folder each time: outreach reads the last import's files again, so they are never overwritten.
        when = f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"
        folder = self.work.out / "page-files" / self.work.tenant / when
        folder.mkdir(parents=True)
        for name, data in files.items():
            (folder / name).write_bytes(data)
        return fields, folder

    def _files(self, fields: Mapping[str, str], folder: Path) -> Reply:
        dates = fields.get("dates", "")
        self.work.read_files(folder, dates=dates if dates in ("mdy", "dmy") else "",
                             end_follow_ups=fields.get("end_follow_ups") == "yes")  # fmt: skip
        return HOME


    # --- loading files into the CRM ---

    def _into(self, crm: str) -> str:
        if crm not in self.loads.choices():
            raise Refused(400, "Loading files into that CRM is not turned on. Ask the person who set up GTM Stack.")
        return crm

    def _load(self, query: Mapping[str, str]) -> Reply:
        if busy := self._working():
            return busy
        crm = self._into(query.get("crm") or self.loads.crm)
        steps = self.loads.screen(crm, lambda done: _at(query.get("page", ""), done),
                                  lambda at, pages: _turn("page", at, pages, f"/load?crm={crm}&amp;"), PER_PAGE)
        return _page(200, f"Load files into {NAMES[crm]}", f'<p><a href="/">Back to the first page</a></p>'
                     f"<h2>Load files into {NAMES[crm]}</h2>{self._said()}{_numbered(steps)}")  # fmt: skip

    def _load_confirm(self, query: Mapping[str, str]) -> Reply:
        if self.loads.ready is None:  # carried out or given up: the first screen says which
            return LOADS
        return _page(200, "Look over every change", page_load.confirm(self.loads.crm, self._load_question()))

    def _load_sure(self, query: Mapping[str, str]) -> Reply:
        if self.loads.ready is None:
            return LOADS
        c = self._load_question()
        if self.approved is None or self.approved[:2] != (c.run_id, c.digest):
            return Reply(303, b"", {"Location": "/load/confirm"})
        return _page(200, "Are you sure?", page_load.sure(self.loads.crm, c))

    def _load_question(self) -> load_run.Confirmation:
        if self.loads.ready is None:  # the same button twice
            raise Refused(409, "That load was started already, or given up. Open Load files to see what happened.")
        return self.loads.question(self.loads.ready)

    def _load_file(self, query: Mapping[str, str]) -> Reply:
        path = self.loads.file(query.get("crm", ""), query.get("name", ""))
        if path is None:
            raise Refused(404, "That file is not there yet.")
        return _file(path.read_bytes(), path.name)

    def _load_files(self, fields: Mapping[str, str], folder: Path) -> Reply:
        self.loads.choose(self._into(fields.get("crm", "")), folder, fields)
        return LOADS

    def _load_answer(self, form: Mapping[str, str]) -> Reply:
        folder = self.loads.home(self._into(self.loads.crm))
        which = form.get("id", "")
        load_run.answer(folder, which, form.get("answer", "?"), form.get("crm_id", ""))
        asked = load_run.questions(folder)
        here = next(i for i, q in enumerate(asked) if q.id == which)
        order = [*range(here, len(asked)), *range(here)]
        on = next((i for i in order if not asked[i].said), here) if form["answer"] else here
        return Reply(303, b"", {"Location": f"/load?crm={self.loads.crm}&page={on // PER_PAGE + 1}"
                                            f"#q-{asked[on].id}"})  # fmt: skip

    def _load_again(self, form: Mapping[str, str]) -> Reply:
        self.loads.get_ready()
        return LOADS

    def _load_approve(self, form: Mapping[str, str]) -> Reply:
        c = self._load_question()
        if not _same(form.get("digest", ""), c.digest):
            raise Refused(409, "This is not the list you were shown. Look it over again.")
        c.check_name(form.get("name", ""))
        self.approved = c.run_id, c.digest, form["name"]
        return Reply(303, b"", {"Location": "/load/sure"})

    def _load_go(self, form: Mapping[str, str]) -> Reply:
        c = self._load_question()
        if self.approved is None or self.approved[:2] != (c.run_id, form.get("digest")) or c.digest != form["digest"]:
            raise Refused(409, "This is not what the approver was shown. Nothing changed. Look it over again.")
        c.check_phrase(form.get("phrase", ""))
        (_, digest, name), self.approved = self.approved, None
        self.loads.go(c.run_id, name=name, phrase=form["phrase"], digest=digest)
        return LOADS

    def _load_check(self, form: Mapping[str, str]) -> Reply:
        crm = self._into(form.get("crm", ""))
        last = self.loads.last(crm)
        if last is None or form.get("run") != last[0]:
            raise Refused(400, "There is no such load to check.")
        self.loads.settle(crm, last[0])
        return LOADS


HOME, LOADS = Reply(303, b"", {"Location": "/"}), Reply(303, b"", {"Location": "/load"})
UPLOADS = ("/files", "/load/files")


def _numbered(steps: Sequence[tuple[str, str, bool]]) -> str:
    return "".join(view.step(n, title, body, opened=opened) for n, (title, body, opened) in enumerate(steps, 1))


def _file(raw: bytes, name: str) -> Reply:
    # The second form carries a name in any language; the first can't, and a quote or a line break would end it.
    plain_name = re.sub(r"[^\w. -]", "_", name, flags=re.ASCII)
    said = f"attachment; filename=\"{plain_name}\"; filename*=UTF-8''{quote(name, safe='', errors='replace')}"
    return Reply(200, raw, {"Content-Type": "text/csv; charset=utf-8", "Content-Disposition": said})


def _page(status: int, title: str, body: str, *, refresh: bool = False, close: bool = True) -> Reply:
    return Reply(status, view.document(title, body, refresh=refresh, close=close).encode("utf-8", "replace"),
                 {"Content-Type": "text/html; charset=utf-8"})  # fmt: skip


def _answered(asked: Sequence[worklist.Proposal]) -> str:
    return f"{sum(bool(p.decision) for p in asked)} of {len(asked)} answered"


def _at(asked: str, done: Sequence[bool]) -> tuple[int, int]:
    """Which screen of a long list to show, and how many there are: the one asked for, else the first with a question
    still open."""
    pages = (len(done) + PER_PAGE - 1) // PER_PAGE
    first = next((i for i, d in enumerate(done) if not d), 0) // PER_PAGE + 1
    return min(int(asked) if re.fullmatch(r"[1-9][0-9]{0,6}", asked) else first, pages), pages


def _turn(kind: str, at: int, pages: int, where: str = "/?") -> str:
    links = "".join(f'<a class="button" href="{where}{kind}={n}">{label}</a>' for n, label in
                    ((at - 1, "Back"), (at + 1, "More")) if 1 <= n <= pages)  # fmt: skip
    return f"<p>Page {at} of {pages}</p><p>{links}</p>"


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8", "replace"), b.encode())


def _form(content_type: str, body: bytes) -> dict[str, str]:
    if content_type.split(";")[0].strip().lower() != "application/x-www-form-urlencoded" or len(body) > FORM_BYTES:
        raise Refused(400, "That form can't be read.")
    try:
        pairs = parse_qsl(body.decode("ascii"), keep_blank_values=True, max_num_fields=20, errors="strict")
    except ValueError:
        raise Refused(400, "That form can't be read.") from None
    if len(dict(pairs)) != len(pairs):  # one field twice: which one was meant?
        raise Refused(400, "That form can't be read.")
    return dict(pairs)


def parts(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, bytes]]:
    """A multipart form's text fields, and its files by a safe name."""
    unread = Refused(400, "Those files can't be read. Choose them again.")
    mark = re.fullmatch(r'multipart/form-data;\s*boundary="?([\w\'()+,./:=?-]{1,70})"?', content_type)
    if not mark:
        raise unread
    first, *chunks = (b"\r\n" + body).split(b"\r\n--" + mark[1].encode())
    if first or not chunks or not chunks.pop().startswith(b"--"):  # a cut-off upload has no end mark
        raise unread
    fields: dict[str, str] = {}
    files: dict[str, bytes] = {}
    for chunk in chunks:
        head, gap, data = chunk.partition(b"\r\n\r\n")
        named = re.search(rb'(?i)^content-disposition: form-data; name="(\w{1,40})"(?:; filename="([^"\r\n]*)")?',
                          head.lstrip(b"\r\n"), re.M)  # fmt: skip
        if not gap or not named:
            raise unread
        if named[2] is None:
            fields[named[1].decode()] = data[:FORM_BYTES].decode("utf-8", "replace")
        elif named[2]:  # an empty file box sends an empty name
            name = _safe_name(named[2].decode("utf-8", "replace"))
            if any(_alike(name) == _alike(n) for n in files):
                raise Refused(400, f"Two files are both named {name}. Rename one and choose them again.")
            files[name] = data
    return fields, files


def _safe_name(given: str) -> str:
    """The file's own name, with nothing in it that could lead out of its folder or hide the file."""
    name = re.sub(r"[^\w .()-]+", "-", re.split(r"[/\\]", unicodedata.normalize("NFC", given))[-1]).lstrip(". -")
    return name[-100:].lstrip(". -") or "file"


def _alike(name: str) -> str:
    """The same for two names that a Mac or Windows would keep as one file."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


class Server(ThreadingHTTPServer):
    daemon_threads = False  # what is being sent is sent before the program ends
    timeout = 0.5

    def __init__(self, app: App, port: int = 0) -> None:
        self.app = app
        super().__init__((HOST, port), Handler)
        app.origin = f"http://{HOST}:{self.server_address[1]}"

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A browser that hangs up is not news, and a traceback could hold what someone typed."""


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 10
    server_version, sys_version = "GTM-Stack", ""

    def do_GET(self) -> None:
        self._answer(b"")

    def do_POST(self) -> None:
        size = self.headers.get("Content-Length", "")
        most = FILES_BYTES if self.path in UPLOADS else FORM_BYTES
        if not re.fullmatch(r"[0-9]{1,12}", size) or int(size) > most:
            self.close_connection = True
            return self._send(Reply(413, b"That is too large to read. Choose fewer or smaller files.",
                                    {"Content-Type": "text/plain; charset=utf-8"}))  # fmt: skip
        try:  # who is asking, before a large body is read
            self.server.app.check("POST", self.path, self._headers())
        except Refused as err:
            return self._send(Reply(err.status, str(err).encode(), {"Content-Type": "text/plain; charset=utf-8"}))
        body = self.rfile.read(int(size))
        if len(body) == int(size):  # else the browser hung up halfway
            self._answer(body)

    def _headers(self) -> dict[str, str]:
        return {k.lower(): v for k, v in self.headers.items()}

    def _answer(self, body: bytes) -> None:
        self._send(self.server.app.handle(self.command, self.path, self._headers(), body))

    def _send(self, reply: Reply) -> None:
        self.send_response(reply.status)
        for k, v in {**HEADERS, **reply.headers, "Content-Length": str(len(reply.body))}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(reply.body)

    def log_message(self, format: str, *args: Any) -> None:
        """Nothing is logged: the first address holds the one-time link."""


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None,
         say: Callable[[str], None] = lambda line: print(line, flush=True),
         show: Callable[[str], object] = webbrowser.open) -> int:  # fmt: skip
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", required=True, help="the business, as in the other commands")
    ap.add_argument("--db", type=Path, default=ROOT / "out" / "warehouse.db")
    ap.add_argument("--out", type=Path, default=ROOT / "out")
    ap.add_argument("--mapping", type=Path, help="the company's field mapping (TOML), as for crm-import")
    ap.add_argument("--launcher", type=Path, metavar="PATH", help="write a file to double-click, and stop")
    args = ap.parse_args(argv)
    if not ig.NAME.fullmatch(args.tenant):
        say("refused: bad tenant id")
        return 1
    out, db = args.out.expanduser().resolve(), args.db.expanduser().resolve()
    mapping = args.mapping.expanduser().resolve() if args.mapping else None
    if args.launcher:
        run = [sys.executable, "-P", "-m", "gtm_stack.cli.page", "--tenant", args.tenant, "--db", str(db), "--out",
               str(out)]  # fmt: skip
        return campaign_metrics.write_program(
            args.launcher.expanduser(), "# Opens GTM Stack in the browser. Close it there, or close this window.",
            shlex.join(run + (["--mapping", str(mapping)] if mapping else [])), say)  # fmt: skip
    app = App(Work(args.tenant, out, db, dict(os.environ if env is None else env), mapping))
    with Server(app) as server:
        address = f"{app.origin}/start?key={app.link}"
        say("GTM Stack is open in your browser. Leave this window open while you use it.")
        if not show(address):
            say(f"If no page opened, open this address in your browser: {address}")
        with contextlib.suppress(KeyboardInterrupt):
            while not app.done():
                server.handle_request()
    say("GTM Stack is closed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
