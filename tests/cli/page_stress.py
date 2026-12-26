"""Stress the page with seeded random people, strangers, names and files.

    PYTHONPATH=src python -m tests.cli.page_stress --runs 1000000 --workers 4 [--start 0] [--only clicks]

One run is one of four things, each from its own seed, so a failure is repeated with `--only KIND --start SEED --runs 1`:

- clicks: a whole visit to the page over a made-up HubSpot account that fails, loses data, dies half way and is edited by
  other people (`tests/crm_writeback/stress.py`). 10 to 40 presses of the buttons that are really on the page, in any
  order: old pages, double clicks, wrong names and phrases, lists edited in a spreadsheet, keys pasted wrong, the program
  closed and opened again, and strangers copying each press. What HubSpot was sent is checked against what the person was
  shown and typed, which the harness reads from the HTML and keeps for itself.
- door: one request that is wrong about who is asking, to a page one press away from cleaning the CRM.
- text: random hostile names and values on every kind of screen, read back from the HTML.
- upload: random files in one form, whole, cut short or damaged.

All data is made up. One run in twenty is `clicks`, the slow one; the others share the rest.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import shutil
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ProcessPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlencode

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.cli import page, page_work
from gtm_stack.cli import page_view as view
from gtm_stack.core.client import Monitor
from gtm_stack.crm_writeback import desk, review, worklist
from gtm_stack.data import warehouse
from tests.cli.page_browser import FORM, ORIGIN, Person, Seen, upload
from tests.crm_writeback import manager as boss
from tests.crm_writeback import stress as crm
from tests.crm_writeback.stress import Account, Died, need

KINDS = ("clicks", *("door", "text", "upload") * 6, "door")
KEY = crm.ENV["GTM_ACME_HS"] + "-key-7Q"
NAME, NO_ONE = "Ana Ruiz", ("", "Ana", "yes", " x ")
ODD = [*"<>&\"'`=\\/ \t\n;", "\u202e", "\u200b", "\u2066", "\ufeff", "\x00", "\x1b", "\ud800", "\u00ad", "\u3164", "\u115f",
       "\u2800", "\u034f", "\ufe0f", "\ufe00", "\U000e0041", "\U000e0101", "é", "e\u0301", "東", "😀", "</bdi>", "</td>",
       "<script>", "<!--", "-->", "&lt;", "&#x3c;", "]]>", "[hidden character 202E]", "(not kept)", " [cut: 9 characters]",
       "\" onfocus=\"x", "' x='", "{0}", "%s", "a", "Birch", "x" * 280]  # fmt: skip
TAGS = {"html", "head", "meta", "title", "link", "body", "main", "header", "h1", "h2", "h3", "form", "input", "button", "p",
        "b", "a", "table", "tr", "td", "th", "div", "details", "summary", "ul", "ol", "li", "br", "textarea", "label", "select", "option", "bdi",
        "span"}  # fmt: skip
# Characters that show as nothing or as a plain space (Unicode's Default_Ignorable_Code_Point, and two blanks).
UNSEEN = {0x34F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, *range(0x180B, 0x1810), *range(0xFE00, 0xFE10),
          *range(0xE0000, 0xE1000)}  # fmt: skip


def hostile(r: random.Random) -> str:
    return "".join(r.choice(ODD) if r.random() < 0.7 else chr(r.choice((r.randrange(0x250), r.randrange(0x110000))))
                   for _ in range(r.randint(0, 12)))  # fmt: skip


# --- text: what is on the screen is what is in the CRM ----------------------------------------------------------------


class Read(HTMLParser):
    """Reads each `<bdi>` back into the text it stands for, and lists the tags."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, tuple[str, ...]]] = []
        self.texts: list[str] = []
        self.shown: list[str] = []  # as the eye has it, without the marks
        self.where = ""
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, tuple(k for k, _ in attrs)))
        if tag == "bdi":
            self.texts.append("")
            self.where = "text"
        elif tag == "span" and self.where:
            self.where = "mark"

    def handle_endtag(self, tag: str) -> None:
        self.where = "" if tag == "bdi" else "text" if tag == "span" and self.where else self.where

    def handle_data(self, data: str) -> None:
        if self.where == "text":
            self.texts[-1] += data
            self.shown.append(data)
        elif self.where == "mark":
            self.texts[-1] += chr(int(data.removeprefix("[hidden character ").removesuffix("]"), 16))


def text(r: random.Random, home: Path) -> tuple[str, object]:
    raw = [hostile(r) for _ in range(12)]
    plain = [f"w{i}" if x else "" for i, x in enumerate(raw)]
    which = r.choice(("pair", "detail", "confirm", "sure", "message", "found", "files"))
    what = r.choice(("field", "cell"))
    # One value said on both sides is not "not kept": keep the two versions of the page alike.
    if raw[4] == raw[5]:
        plain[5] = plain[4]
    if raw[6].split("=", 1)[-1] == raw[7].split("=", 1)[-1]:
        raw[7], plain[7] = raw[6], plain[6]

    def draw(t: Sequence[str], real: bool) -> str:
        if which == "pair":
            d = {"keep_domain": t[0], "merge_domain": "", "keep_contacts": t[2], "merge_contacts": "",
                 "keep_deals": "1", "merge_deals": "2"}  # fmt: skip
            p = worklist.Proposal("merge a b", "merge", "company", "a", t[4], t[3], "", "b", t[5], "merge", d)
            return view.pair(p, {"region": t[8]}, {"employees": t[9]})
        if which == "detail":
            return view.detail(worklist.Proposal(t[10], "correct", "company", "a", t[0], "empty", "", field=t[1],
                                                 value_now=t[2], change_to=t[3]))  # fmt: skip
        if which == "files":
            return view.clean_files({"clean": [t[0]], "before": [t[1]], "to-approve": [], "taken-out": [t[2]]})
        if which == "message":
            return view.message(t[0] or "x", bad=True)
        if which == "found":
            return view.found("hubspot", "now", {"accounts": 1, "contacts": 0, "opportunities": 0}, 1, [
                {"record": "company", "name": t[0], "record_id": t[1], "problem": t[2]}])  # fmt: skip
        c = desk.Confirmation("r", t[0], NAME, "MERGE 1", [{"record_id": "1", "name": t[11], "field": t[1], "before": t[2],
                                                            "after": t[3]}], [t[4]], home, home, [t[5]], "0" * 64)  # fmt: skip
        after = [{"record_id": "1", "from_record_id": "2", "name": t[6], "what": what, "field": "f",
                  "value_after": t[7], "value_replaced": "z" + t[8]}]  # fmt: skip
        ready = page_work.Ready("hubspot", "r", "", [(t[9], t[10])])
        return view.confirm(ready, c, after, {"to-approve": [t[0]]} if t[1] else {}) if which == "confirm" else view.sure(ready, c)

    got, calm = Read(draw(raw, True)), Read(draw(plain, False))
    marks = sum(1 for tag, _ in got.tags if tag == "span") - sum(1 for tag, _ in calm.tags if tag == "span")
    need([t for t in got.tags if t[0] != "span"] == [t for t in calm.tags if t[0] != "span"] and marks >= 0,
         "a name never becomes part of the page", which, raw)  # fmt: skip
    need(len(got.texts) == len(calm.texts), "every text is shown", which, raw)
    if which != "found":  # its cells drop the list's own quote mark
        known = {x[:view.LONGEST] for x in raw} | {("z" + x)[:view.LONGEST] for x in raw} | set(calm.texts)
        ours = {"confirm": (raw[4], raw[10]), "sure": (raw[5],)}.get(which, ())  # our own lines, never cut at a name's length
        known |= {x[:view.WARNING] for x in ours}
        need(all(len(t) > view.LONGEST for t in got.texts for x in ours if len(x) > view.LONGEST and t == x[:view.LONGEST]),
             "a warning is not cut", which)  # fmt: skip
        for t in got.texts:
            need(t in known or t.capitalize() in known, "every text is shown as it is", which, t)
    last = ""
    for ch in "".join(got.shown):
        bad = unicodedata.category(ch) in ("Cc", "Cf", "Cs") and ch not in "\n\t"
        emoji = ch == "\ufe0f" and unicodedata.category(last or "a").startswith("S")
        need(not bad and (ord(ch) not in UNSEEN or emoji), "nothing hidden is on the page unmarked", which, hex(ord(ch)))
        last = ch
    return which, (which, raw)


# --- upload -----------------------------------------------------------------------------------------------------------


def files(r: random.Random, home: Path) -> tuple[str, object]:
    names = ["a.csv", "A.CSV", "é.csv", "e\u0301.csv", "../../x.csv", "C:\\y\\b.csv", ".hid.csv", "--o.csv", "a b (1).csv",
             "ß.csv", "ss.csv", "a\x00.csv", "x" * 150 + ".csv", "..", "con\u202evsc.csv", "日本.csv"]  # fmt: skip
    mark = "----WebKitFormBoundary" + "".join(r.choice("abcXYZ019") for _ in range(16))
    bits = [b"\r\n", b"--", mark.encode()[:-1], b"\r\n--", b"\r\n\r\n", b"\x00\xff", b"a,b\n", b'name="x"', b"-", b"\r", b"\n"]
    given = {n: b"".join(r.choice(bits) for _ in range(r.randint(0, 20))) for n in r.sample(names, r.randint(1, 5))}
    given = {n: d for n, d in given.items() if b"\r\n--" + mark.encode() not in b"\r\n" + d + b"\r\n"}
    asked = {"dates": r.choice(("", "mdy", "é", "x" * 50))}
    kind, body = upload(given, asked, mark)
    how = r.choice(("whole", "cut", "flipped", "typed"))
    if how == "cut":
        body = body[:r.randrange(len(body) - 2)]
    elif how == "flipped":
        at = r.randrange(len(body))
        body = body[:at] + bytes([body[at] ^ 1 << r.randrange(8)]) + body[at + 1:]
    elif how == "typed":
        kind = r.choice(("", "multipart/form-data", kind[:-1], kind + "x", kind.replace("multipart", "text"), kind + "\r\nx: y"))
    case = (body + kind.encode()).replace(mark.encode(), b"*")  # the same but for its random mark is the same case
    try:
        fields, out = page.parts(kind, body)
    except page.Refused as err:
        clash = "both named" in str(err)
        need(err.status == 400 and (how != "whole" or clash), "a whole upload is read", given, str(err))
        return f"{how}: refused", case
    need(how in ("whole", "flipped"), "a cut or mistyped upload is never read in part", how, given)
    if how == "whole":
        need(sorted(out.values()) == sorted(given.values()) and fields == asked, "files arrive byte for byte", given, out)
    for n in out:
        need((home / n).resolve().parent == home.resolve() and not n.startswith((".", "-")) and len(n) <= 100
             and not re.search(r'[/\\\x00-\x1f"]', n), "a file name can't lead out of its folder", n)  # fmt: skip
    same = Counter(unicodedata.normalize("NFD", unicodedata.normalize("NFD", n).casefold()) for n in out)
    need(not same or max(same.values()) == 1, "two files never land on one (as a Mac sees names)", list(out))
    return f"{how}: read", case


# --- clicks and the door ----------------------------------------------------------------------------------------------


class Held:
    """In place of a thread: the work waits until the harness lets it go."""

    waiting: Callable[[], None] | None = None

    def __init__(self, target: Callable[[], None]) -> None:
        Held.waiting = target

    def start(self) -> None: ...


class Visit:
    """One business, and someone at its page. What they were shown and typed is kept here, apart from the program."""

    def __init__(self, r: random.Random, home: Path, attack: str) -> None:
        self.r, self.a, self.out = r, Account(r, attack), home / "out"
        self.a.patient = True  # the page waits for the CRM
        shutil.rmtree(self.out, ignore_errors=True)
        (self.out / "crm" / "hubspot").mkdir(parents=True)
        shutil.copy(blank(home, "business"), self.out / "warehouse.db")
        self.lists = self.out / "cleanup" / "acme" / "hubspot"
        self.said: dict[str, tuple[str, str]] = {}  # question -> the answer, and the record it keeps or the value typed
        self.shown: set[tuple[str, str]] | None = None  # the merges read on the last /confirm, while nothing changed
        self.named = self.warned = False  # the approver's name was taken; they then read "Are you sure?"
        self.phrase = self.trial = ""
        self.yes: tuple[str, set[str]] | None = None  # the run the manager approved, and the records they kept apart
        self.replies: list[tuple[str, str, set[str], bool]] = []  # each answer they gave: its run, its text, the same, a yes
        self.old: list[tuple[dict[str, Any], str, dict[str, str]]] = []  # presses that can be made again, stale or not
        self.kept: dict[int, tuple[str, str]] = {}  # by such a form, the two records as they stood on that screen
        self.cleaned = 0
        self.start = repr(sorted((i, sorted(c.items())) for i, c in self.a.co.items()))
        self.known: dict[str, tuple[str, str]] = {}  # the name and website of each company when it was last read
        self.open(key=r.random() < 0.9)
        self.read()

    def open(self, *, key: bool) -> None:
        """Start the program: all it held in memory is gone."""
        env = {"GTM_ACME_HS": KEY} if key else {}
        self.work = page_work.Work("acme", self.out, self.out / "warehouse.db", env, transport=self.a,
                                   sleep=self.a.wait, clock=lambda: 0.0)  # fmt: skip
        self.p = Person(page.App(self.work))
        self.changed()
        Held.waiting = None

    def changed(self) -> None:
        """What was ready is out of date: every screen has to be read again."""
        self.shown, self.named, self.warned = None, False, False

    def read(self) -> None:
        """What reading the CRM in again ends with."""
        path = self.out / "crm" / "hubspot" / "warehouse.db"
        shutil.copy(blank(self.out.parent, "crm"), path)
        conn = warehouse.connect(path)
        with conn:
            warehouse.load(conn, "accounts", [
                {"account_id": f"hubspot:{i}", "domain": c["domain"], "name": c["name"], "segment_id": None,
                 "employees": None, "region": c["country"] or None, "owner_id": None, "source_ids": json.dumps({"hubspot": i}),
                 "merged_into": None, "deleted_in_crm_at": None} for i, c in self.a.co.items()])  # fmt: skip
        conn.close()
        path.with_name("records_to_fix.csv").write_text("record,record_id,name,problem\n", encoding="utf-8")
        was, now = self.said, {f"hubspot:{i}": (c["name"], c["domain"]) for i, c in self.a.co.items()}
        self.work._go("Reading HubSpot", lambda: self.work._lists("hubspot"))
        self.go()
        self.changed()
        if (self.lists / worklist.MADE).is_file():
            self.said = self.saved()
            for which, (said, keep) in was.items():
                same = all(now.get(i) == self.known.get(i) for i in which.split()[1:])
                if which.startswith("merge ") and said and same and which in self.said:
                    need(self.said[which] == (said, keep), "an answer outlives a new list that asks the same", which)
        self.known = now

    def saved(self) -> dict[str, tuple[str, str]]:
        """The answers in the files, read without the code under test."""
        out = {}
        for name in (worklist.MERGES, worklist.FIXES):
            with (self.lists / name).open(encoding="utf-8-sig", newline="") as f:
                for x in csv.DictReader(f):
                    if "keep_record_id" in x:
                        two = sorted((x["keep_record_id"], x["merge_record_id"]))
                        out[f"merge {x['record']} " + " ".join(two)] = x["decision"], x["keep_record_id"]
                    else:
                        out[f"correct {x['record']} {x['record_id']} {x['field']}"] = x["decision"], x["change_to"]
        return out

    def guess(self, which: str) -> str:
        with (self.lists / worklist.FIXES).open(encoding="utf-8-sig", newline="") as f:
            return next(x["guess"] for x in csv.DictReader(f)
                        if which == f"correct {x['record']} {x['record_id']} {x['field']}").removeprefix("'")  # fmt: skip

    def go(self) -> None:
        """Let the work in the background run to its end, or die with the program."""
        todo, Held.waiting = Held.waiting, None
        if todo is None:
            return
        try:
            todo()
        except Died:
            self.open(key=self.r.random() < 0.7)

    def look(self, target: str = "/") -> Seen | None:
        r = self.p.get(target.split("#")[0])
        need(r.status in (200, 303, 409, 404, 400), "the page always answers", target, r.status, r.body[-400:])
        if r.status == 303:
            return None
        body = r.body.decode()
        need(KEY not in body, "a key is never on the page")
        seen = Seen(body)
        need({t for t, _ in seen.tags} <= TAGS, "nothing from a CRM becomes part of the page")
        need(r.status != 200 or self.work.running() or target == "/closed" or seen.links or seen.forms, "there is always a way on")
        return seen if r.status == 200 else None

    def press(self, form: dict[str, Any], value: str = "", **typed: str) -> int:
        """Press a button; first, sometimes, a stranger's copy of the same press."""
        r, before = self.r, self.a.writes_seen
        if r.random() < 0.1:
            was, work = self.saved(), Held.waiting
            self.p.headers, mine = {**self.p.headers}, self.p.headers
            wrong = r.choice(("origin", "host", "cookie"))
            if wrong == "cookie":
                self.p.headers["cookie"] = "gtm_page=guess"
            elif wrong == "host":
                self.p.headers["host"] = "evil.test"
            body = {**form["fields"], **typed, **({"answer": value} if value else {})}
            got = self.p.post(form["action"], body, origin="http://evil.test" if wrong == "origin" else ORIGIN)
            self.p.headers = mine
            need(got.status == 403 and self.saved() == was and Held.waiting is work, "a stranger's press does nothing", wrong)
        got = self.p.press(form, value, **typed)
        self.old.append((form, value, typed))
        need(got.status in (200, 303, 400, 404, 409), "every press gets an answer", form["action"], got.status, got.body[-400:])
        need(self.a.writes_seen == before, "a press by itself sends nothing", form["action"])
        return got.status

    def answer(self, form: dict[str, Any], value: str, kept: tuple[str, str], typed: dict[str, str]) -> None:
        """An answer, and what it must have done to the files. `kept`: the two records in the order on the screen."""
        self.kept[id(form)] = kept
        which, ok = form["fields"]["id"], self.press(form, value, **typed) == 303
        if ok:
            self.changed()
            need(which in self.said, "an answer is to a question on the list", which)
            said, what = self.said[which]
            need(not kept[0] or what == kept[0], "an answer is to the pair as it was shown", which, what, kept)
            if value == "swap":
                self.said[which] = said, kept[1]
            else:
                typed_in = typed.get("change_to", form["fields"].get("change_to", "")).strip()
                self.said[which] = ("yes", self.guess(which)) if value == "guess" else (value, kept[0] or typed_in)
        now = self.saved()
        same = {k: (v[0], v[1].removeprefix("'")) for k, v in now.items()} == {
            k: (v[0], v[1].removeprefix("'")) for k, v in self.said.items()}  # fmt: skip
        need(same, "the files hold each answer as it was pressed, and no other", which, value, ok)

    def manager(self, seen: Seen) -> None:
        """What stands on the first page before a cleanup may be looked over: ask the manager, and read their answer."""
        r = self.r
        for form in [f for f in seen.forms if f["action"] == "/review/ask"][:1]:
            if not self.waiting() or r.random() < 0.1:
                self.press(form, by=r.choice(("Ray Pike", "Ray Pike", "Ray Pike", "Ray", "")))
        run = self.waiting()
        if not run or r.random() < 0.1:
            return
        got = self.p.get("/review/request")
        need(got.status == 200 and KEY.encode() not in got.body, "the page for the manager can be sent")
        page = got.body.decode("ascii")
        items = boss.shown(page)["items"]
        no = {i for i in range(len(items)) if r.random() < 0.2} if r.random() < 0.5 else set()
        back = "Not these" if r.random() < 0.1 else ""
        text = boss.answer(page, skip=no, back=back)
        self.replies.append((run, text, {re.findall(r", id (\d+), ", items[i]["goes"])[-1] for i in no if not items[i]["field"]}, not back))
        if r.random() < 0.2:  # cut off, changed on the way, or an older one
            i = r.randrange(len(text))
            self.reply(r.choice((text[:i], text[:i] + r.choice("AZ09") + text[i + 1:], r.choice(self.replies)[1], "yes", "")))
        self.reply(f"Hi Ray,\r\n> {text[:70]}\r\n> {text[70:]}\r\nAna")

    def waiting(self) -> str:
        asked = self.work.asked("hubspot")
        return asked.run_id if asked and asked.status == "asked" else ""

    def reply(self, text: str) -> None:
        run = self.waiting()
        ok = self.p.post("/review/answer", {"answer": text}).status == 303
        sent = [x for x in self.replies if x[1] in re.sub(r"[\s>]", "", text)]
        need(not ok or (sent and sent[-1][0] == run), "only the manager's own answer to this request is taken", text, run)
        if ok:
            self.yes = (run, sent[-1][2]) if sent[-1][3] else None

    def confirm(self) -> dict[str, Any] | None:
        if self.r.random() < 0.9 and (home := self.look()):
            self.manager(home)
        seen = self.look("/confirm")
        if seen is None:
            return None
        ready = self.work.ready
        need(self.yes and ready and ready.run_id == self.yes[0], "nothing is looked over before the manager said yes", self.yes)
        lines = seen.text.split("merge ")[1:] if "Records that become one" in seen.text else []
        ids = [re.findall(r", id (\d+), ", x) for x in lines]
        self.shown = {(x[1], x[0]) for x in ids if len(x) >= 2}
        need(not self.yes or not {gone for _, gone in self.shown} & self.yes[1], "what the manager skipped is left out", self.yes)
        return seen.form("/approve")

    def clean(self, form: dict[str, Any], phrase: str) -> None:
        """The last press. Only this one may lead to a change, and only to what was shown."""
        a = self.a
        asked, updated, merged = len(a.asked), len(a.updated), len(a.merged)
        ready = self.shown is not None and self.named and self.warned and phrase.strip() in {self.phrase, self.trial} - {""}
        ok = self.press(form, phrase=phrase) == 303
        need(not ok or ready, "nothing is cleaned without every screen", self.shown, self.named, self.warned, phrase)
        if not ok:
            return
        shown, said = {(a.now(keep), gone) for keep, gone in self.shown or ()}, dict(self.said)
        if self.r.random() < 0.2:
            self.meanwhile()
        a.armed = a.attack != "calm"
        before, program = a.writes_seen, self.work
        self.go()
        a.armed = False
        if self.work is not program and a.writes_seen > before:
            seen = self.look()
            last = self.work.last("hubspot")
            # It can die after the last change, reading the CRM once more. Then every change has its line on the page,
            # and one that someone edited meanwhile asks for a check by itself.
            whole = a.stop_at is None and last is not None and not last.open and (
                last.merges["merged"] + last.merges["merged_check"] == len(a.merged) - merged) and (
                not last.merges["merged_check"] or (seen is not None and "need a look" in seen.text))  # fmt: skip
            need(seen and not seen.questions() and ("cut off before it finished" in seen.text or whole),
                 "a cleanup that was cut off is checked before anything else")  # fmt: skip
        since = a.merged[:merged]  # a list can be cleaned twice: an answer then stands for the ids those records have now
        now_id = {i: i for x in said for i in x.split()[1:]}
        for m in since:
            old = f"hubspot:{m['keep']}", f"hubspot:{m['gone']}"
            now_id = {i: f"hubspot:{m['result']}" if to in old else to for i, to in now_id.items()}
        answers: dict[str, list[tuple[str, str]]] = {}
        for which, (yes, value) in said.items():
            kind, *rest = which.split(" ")
            if kind == "merge":
                rest, value = [rest[0], *sorted(now_id[i] for i in rest[1:])], now_id[value]
            else:
                rest = [now_id.get(i, i) for i in rest]
            answers.setdefault(" ".join((kind, *rest)), []).append((yes, value))
        goes: dict[str, set[str]] = {}  # each record by those a yes merges it into
        for which, given in answers.items():
            if which.startswith("merge company "):
                for keep in (value for yes, value in given if yes == "yes"):
                    for i in {*which.split(" ")[2:]} - {keep}:  # none, once an earlier run made the two one
                        goes.setdefault(i, set()).add(keep)
        root: dict[str, str] = {}
        for m in a.merged[merged:]:
            root[m["result"]] = root.get(m["keep"], m["keep"])
        for keep, gone in a.asked[asked:]:
            pair = root.get(keep, keep), gone
            need(self.yes and gone not in self.yes[1], "nothing is merged that the manager did not approve", pair, self.yes)
            need(pair in shown, "only the merges on the screen are sent", pair, shown)
            two = sorted(f"hubspot:{i}" for i in pair)
            given, ends = answers.get("merge company " + " ".join(two), []), {f"hubspot:{gone}"}
            for _ in goes:  # one that went into a record which was to be merged itself goes along with it
                ends |= {x for i in ends for x in goes.get(i, ())}
            need(f"hubspot:{pair[0]}" in ends and "no" not in dict(given), "only a yes is merged, the way round "
                 "it was shown", pair, said)  # fmt: skip
        for obj, rid, f, _, now, *_ in a.updated[updated:]:
            record = "company" if obj == "companies" else "contact"
            given = answers.get(f"correct {record} hubspot:{rid} {f}", [])
            need(any(yes == "yes" and (str(now) in (value, value.removeprefix("'")) or (
                f == "score" and float(now) == float(value))) for yes, value in given),  # 1e3 is written as 1000
                "only a typed value is written", rid, f, now, given)  # fmt: skip
        self.cleaned += len(a.asked) > asked or len(a.updated) > updated
        self.changed()

    def meanwhile(self) -> None:
        """Presses while the work goes on are all refused."""
        for form, value, typed in self.r.sample(self.old, min(3, len(self.old))):
            need(self.p.press(form, value, **typed).status == 409, "one thing at a time", form["action"])
        need("seconds so far" in self.p.see().text, "the page says it is working")


BLANK: dict[tuple[Path, str], Path] = {}


def blank(home: Path, which: str) -> Path:
    """A database with its tables made, to copy (making them is the slow part): the business's own, or the CRM's copy."""
    path = home / f"{which}.db"
    if BLANK.get((home, which)) is None:
        path.unlink(missing_ok=True)
        conn = warehouse.connect(path)
        warehouse.migrate(conn)
        if which == "business":
            ig.connect(conn, "acme", "hubspot-write", {"token": "env:GTM_ACME_HS"}, settings=crm.SETTINGS)
            ok, why = ig.test(conn, "acme", "hubspot-write", transport=Account(random.Random(0), "calm"),
                              audit=guard.ListAudit(), monitor=Monitor(), env={"GTM_ACME_HS": KEY})  # fmt: skip
            assert ok, why
            ig.enable(conn, "acme", "hubspot-write")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.close()
        BLANK[home, which] = path
    return path


def clicks(r: random.Random, home: Path, attack: str) -> tuple[str, object]:
    v = Visit(r, home, attack)
    for _ in range(r.choice((0, 3, 9))):  # someone who gets on with it, to start with
        seen = v.look()
        for table, form in seen.questions()[:1] if seen else ():
            v.answer(form, "yes", (table["Record number"][0], table["Record number"][1]), {})
        for form in [f for f in seen.forms if f["action"] == "/plan"] if seen else ():
            v.press(form)
            v.changed()
            v.go()
    for _ in range(r.randint(10, 40)):
        act(v, r)
        if Held.waiting is not None:
            if r.random() < 0.1:
                v.meanwhile()
            v.go()
        need(v.work.job is None or not v.work.running(), "no work is left hanging")
    v.look()
    done = "cleaned" if v.cleaned else "nothing cleaned"
    return f"{attack}: {done}", (v.start, [(f["action"], x, t) for f, x, t in v.old])


def act(v: Visit, r: random.Random) -> None:
    what = r.random()
    if v.shown is not None:  # on to the next screen, most of the time, or off to the spreadsheet
        what = r.choice((0.7, 0.7, 0.7, 0.7, 0.7, 0.7, 0.96, what, what, what))
    seen = v.look() if what < 0.6 else None
    if seen is not None and what < 0.38:
        asked = seen.questions()
        if asked:
            table, form = r.choice(asked)
            keep, gone = table["Record number"][:2]
            said = r.choice(("yes", "yes", "yes", "no", "not sure", "swap"))
            v.answer(form, said, (keep, gone), {})
            if r.random() < 0.1 and said != "swap":  # a double click
                v.answer(form, said, (keep, gone), {})
    elif seen is not None and what < 0.45:
        more = v.look(f"/?details={r.randint(1, 3)}")
        bulk = [f for f in more.forms if f["action"] == "/answer-all"] if more is not None else []
        if bulk and r.random() < 0.3:
            form, said = r.choice(bulk), r.choice(("yes", "no"))
            had = v.saved()
            if v.press(form, said) == 303:
                v.changed()
            has = v.saved()
            need(all(has[i] == x or (x[0] == "" and x[1] and has[i] == (said, x[1])) for i, x in had.items()),
                 "one answer for many touches only what is ready and still open")  # fmt: skip
            v.said = has
        elif more is not None and more.details():
            form = r.choice(list(more.details().values()))
            said = r.choice(("yes", "yes", "no", "not sure"))
            if any(b[1] == "guess" for b in form["buttons"]) and r.random() < 0.5:
                said = "guess"
            v.answer(form, said, ("", ""), {"change_to": r.choice(("Ely", "Napa", *crm.WORDS))} if r.random() < 0.7 else {})
    elif seen is not None and what < 0.57:
        for form in [f for f in seen.forms if f["action"] in ("/plan", "/check", "/go-on")][-1:]:
            if v.press(form) == 303:
                v.changed()
        for form in [f for f in seen.forms if f["action"] == "/key"][:1] if r.random() < 0.5 else ():
            v.press(form, key=r.choice((KEY, KEY, KEY, "", "wrong")))
    elif what < 0.6 and v.old:  # an old page, or the last press again
        form, value, typed = v.old[-1] if r.random() < 0.5 else r.choice(v.old)
        if form["action"] not in ("/answer", "/clean", "/approve"):
            if v.press(form, value, **typed) == 303 and form["action"] != "/key":
                v.changed()
        elif form["action"] == "/clean":
            v.clean(form, typed["phrase"])
        elif form["action"] == "/answer" and (v.lists / worklist.MADE).is_file():
            v.answer(form, value, v.kept[id(form)], typed)
    elif what < 0.85:
        approve(v, r)
    elif what < 0.89:
        v.read()
    elif what < 0.92:
        v.open(key=r.random() < 0.8)
    elif what < 0.95:
        v.a.edit()
    elif what < 0.97 and (v.lists / worklist.MADE).is_file():  # someone opens the list in a spreadsheet
        path = v.lists / r.choice((worklist.MERGES, worklist.FIXES))
        was = path.read_bytes()
        crm.spoil(r, path)
        v.look()
        path.write_bytes(was)
        if b"\r\nyes," in was:  # and changes their mind there: what was ready is not what they want any more
            path.write_bytes(was.replace(b"\r\nyes,", b"\r\nno,", 1))
            v.changed()
            v.said = v.saved()
    else:
        for name in page.FILES:
            need(v.p.get(f"/file/{name}").status in (200, 404), "a file is there or it is not", name)


def approve(v: Visit, r: random.Random) -> None:
    """The approver's two screens, as far as someone gets."""
    form = v.confirm()
    if form is None or r.random() < 0.1:
        return
    name = r.choice((NAME, "Ray Pike")) if r.random() < 0.9 else r.choice(NO_ONE)
    ok = v.press(form, name=name) == 303
    need(ok == (name not in NO_ONE), "only a full name is taken", name, ok)
    v.named = v.named or ok
    v.warned = False
    seen = v.look("/sure")
    need((seen is not None) == v.named, "the last screen needs the one before")
    if seen is None:
        return
    v.warned, v.phrase = True, re.findall(r"type ((?:MERGE \d+)?(?: AND )?(?:CHANGE \d+)?)", seen.text)[-1]
    v.trial = next(iter(re.findall(r"Type (TRY 1(?: AND CHANGE \d+)?) instead", seen.text)), "")
    if r.random() < 0.2:
        act(v, r)  # looks away in between
        if Held.waiting is not None:
            return
    if v.trial and r.random() < 0.3:
        asked = len(v.a.asked)
        v.clean(seen.form("/clean"), v.trial)
        need(len(v.a.asked) <= asked + 1, "a trial merges no more than it says", v.a.asked)
        return
    v.clean(seen.form("/clean"), v.phrase if r.random() < 0.85 else r.choice(("", "yes", v.phrase.lower(), v.phrase + "0")))


DOOR: dict[Path, tuple[Visit, dict[str, str]]] = {}


def door(r: random.Random, home: Path) -> tuple[str, object]:
    """Every request here is wrong in who asks, from where, or what for, and must change nothing."""
    if home not in DOOR:
        place = home / "door"
        place.mkdir(exist_ok=True)
        for seed in range(100):  # the first account with a merge to confirm
            v = Visit(random.Random(seed), place, "calm")
            for _, form in v.p.see().questions():
                v.press(form, "yes")
            v.p.post("/plan", {})
            v.go()
            first = v.confirm()
            if first is not None and v.shown:
                break
        v.press(first or {}, name=NAME)
        DOOR[home] = v, v.p.see("/sure").form("/clean")["fields"] | {"phrase": f"MERGE {len(v.shown or ())}"}
    v, last = DOOR[home]
    app, work = v.p.app, v.work
    good = v.p.headers | {"origin": ORIGIN, "content-type": FORM}
    cookie = good["cookie"]
    asks = {"/clean": last, "/close": {}, "/plan": {}, "/key": {"key": "x"}, "/read": {"crm": "hubspot"},
            "/approve": {"digest": last["digest"], "name": NAME}, "/check": {"run": "x"}, "/go-on": {"run": "x"},
            "/review/ask": {"by": NAME}, "/review/answer": {"answer": "GTM-REVIEW"},
            "/answer": {"id": next(iter(v.said)), "seen": "", "answer": "no"}, "/files": {}}  # fmt: skip
    method, target = r.choice(("POST", "POST", "GET")), r.choice(list(asks))
    junk = hostile(r).encode("utf-8", "replace").decode()
    headers, body = dict(good), urlencode(asks[target] | ({"note": junk} if r.random() < 0.7 else {})).encode()
    if r.random() < 0.7:  # what else a stranger's browser may send
        headers[r.choice(("referer", "x-forwarded-host", "forwarded", "content-length", "sec-fetch-site"))] = junk
    guess = "".join(r.choice("abcXYZ019-_") for _ in range(r.choice((0, 1, 43))))
    wrong = r.choice(("host", "origin", "cookie", "no cookie", "no origin", "path", "link", "method"))
    if wrong == "host":
        headers["host"] = r.choice(("evil.test", "localhost:8123", "127.0.0.1", "127.0.0.1:81230", "[::1]:8123", guess, "127.0.0.1:8123.",
                                    " 127.0.0.1:8123", "127.0.0.1:8123@evil.test", "evil.test:8123", "0.0.0.0:8123"))  # fmt: skip
    elif wrong == "origin":
        method = "POST"
        headers["origin"] = r.choice(("null", "http://evil.test", "https://127.0.0.1:8123", ORIGIN + "0", ORIGIN + "/", ORIGIN.upper(),
                                      "http://localhost:8123", f"http://{guess}", ORIGIN + ".evil.test", ""))  # fmt: skip
    elif wrong == "cookie":
        value = cookie.split("=", 1)[1]
        near = value[:-1] + r.choice("abcXYZ019-_")
        headers["cookie"] = r.choice((f"gtm_page={guess}", f"x{cookie}", f"gtm_page={value[:-1]}", f"gtm_page={value}x", value,
                                      f"gtm_page={near if near != value else ''}", f"other={value}", "gtm_page=é", ";;=;",
                                      cookie.upper().replace("GTM_PAGE", "gtm_page") + "!"))  # fmt: skip
    elif wrong in ("no cookie", "no origin"):
        method = "POST"
        del headers[wrong.removeprefix("no ")]
    elif wrong == "path":
        target = r.choice(("/file/../warehouse.db", "/file/%2e%2e/warehouse.db", "//evil.test/clean", "/clean/", "/CLEAN", "/clean%00", "/" + guess,
                           "/file/worklist.json", "/file/", "", "*", "http://[/", "/style.css/..", "/start/../clean"))  # fmt: skip
        target = "/x" + guess if target == "/" else target
    elif wrong == "link":
        method, target, headers = "GET", f"/start?key={r.choice((guess, '', cookie, app.cookie, '%00', 'é'))}", {"host": good["host"]}
    else:
        method = r.choice(("GET", "HEAD", "PUT", "DELETE", "OPTIONS", "post", ""))
    if r.random() < 0.5 and wrong != "link":
        target += "?" + junk
    before = _state(v)
    got = app.handle(method, target, headers, body)
    need(400 <= got.status < 500, "a wrong request is refused", wrong, method, target, headers, got.status)
    need(_state(v) == before and Held.waiting is None and not work.running(), "a wrong request changes nothing", wrong, target)
    need("Set-Cookie" not in got.headers and app.cookie.encode() not in got.body and KEY.encode() not in got.body,
         "a refusal gives nothing away", wrong)  # fmt: skip
    return wrong, (method, target, sorted((k, x) for k, x in headers.items() if (k, x) != ("cookie", cookie)), body)


def _state(v: Visit) -> tuple[object, ...]:
    now = [(p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in sorted(v.lists.iterdir()) if p.is_file()]
    return now, v.a.calls, v.work.ready, v.p.app.approved, v.p.app.closed_at, dict(v.work.env), v.p.app.link


# --- running them -----------------------------------------------------------------------------------------------------


@patch.object(desk, "TRY", 1)  # so that a small CRM gets a trial too
@patch.object(review, "ROUNDS", 1)  # a passcode is slow on purpose
def run(seed: int, kind: str, home: Path) -> tuple[str, object]:
    """How it ended, and what was thrown, to count how many cases were different."""
    r = random.Random(f"{kind}:{seed}")
    if kind == "text":
        return text(r, home)
    if kind == "upload":
        return files(r, home)
    real, page_work.threading.Thread = page_work.threading.Thread, Held  # type: ignore[attr-defined]
    try:
        if kind == "door":
            return door(r, home)
        attack = r.choice(("calm", "calm", "faults", "crash", "edits", "loses", "slow", "everything"))
        return clicks(r, home, attack)
    finally:
        page_work.threading.Thread = real  # type: ignore[attr-defined]


def batch(job: tuple[int, int, str | None]) -> tuple[Counter[str], list[str], set[bytes]]:
    start, count, only = job
    ends: Counter[str] = Counter()
    broken: list[str] = []
    cases: set[bytes] = set()
    with tempfile.TemporaryDirectory(dir="/dev/shm" if Path("/dev/shm").is_dir() else None) as tmp:
        for seed in range(start, start + count):
            kind = only or KINDS[seed % len(KINDS)]
            try:
                end, case = run(seed, kind, Path(tmp))
                ends[f"{kind}: {end}"] += 1
                cases.add(hashlib.blake2b(f"{kind} {case!r}".encode(), digest_size=8).digest())
            except Exception as err:
                DOOR.clear()
                Held.waiting = None
                ends[f"{kind}: BROKEN"] += 1
                broken.append(f"seed {seed} {kind}: {type(err).__name__}: {err}")
    DOOR.clear()
    BLANK.clear()
    return ends, broken[:50], cases


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=2000)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--only", choices=("clicks", "door", "text", "upload"))
    ap.add_argument("--show", type=int, default=20)
    args = ap.parse_args(argv)
    size, began = 100, time.monotonic()
    jobs = [(s, min(size, args.start + args.runs - s), args.only)
            for s in range(args.start, args.start + args.runs, size)]  # fmt: skip
    ends: Counter[str] = Counter()
    broken: list[str] = []
    cases: set[bytes] = set()
    with ProcessPoolExecutor(args.workers) as pool:
        for got, bad, new in pool.map(batch, jobs):
            ends += got
            broken += bad
            cases |= new
    for k, n in sorted(ends.items()):
        print(f"{n:>9}  {k}")
    print(f"{sum(ends.values())} runs, {len(cases)} of them different, in {time.monotonic() - began:.0f}s; {len(broken)} broken promise(s) listed")
    for line in broken[:args.show]:
        print("  " + line)
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())
