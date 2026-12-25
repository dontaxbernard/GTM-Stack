"""A person at the page, for its tests: reads the HTML it is sent and presses the buttons that are really on it."""

from __future__ import annotations

import csv
import time
from collections.abc import Collection
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from gtm_stack.cli import page
from tests.crm_writeback import manager

ORIGIN = "http://127.0.0.1:8123"
FORM = "application/x-www-form-urlencoded"
VOID = {"meta", "link", "input", "br"}


class Seen(HTMLParser):
    """The page as a browser has it: the text of each table cell, each form with its fields and buttons, every tag."""

    def __init__(self, html: str) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.forms: list[dict[str, Any]] = []
        self.tables: list[list[list[str]]] = []
        self.links: list[str] = []
        self.text = ""
        self.open: list[str] = []
        self.feed(html)
        self.close()
        assert self.open == [], f"unclosed tags: {self.open}"

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        self.tags.append((tag, a))
        if tag not in VOID:
            self.open.append(tag)
        if tag == "form":
            self.forms.append({"action": a["action"], "fields": {}, "buttons": [], "tables": len(self.tables)})
        elif tag == "input" and (a.get("type") == "hidden" or "value" in a):
            self.forms[-1]["fields"][a["name"]] = a["value"]
        elif tag == "button" and "name" in a:
            self.forms[-1]["buttons"].append((a["name"], a["value"], "aria-pressed" in a))
        elif tag == "table":
            self.tables.append([])
        elif tag == "tr":
            self.tables[-1].append([])
        elif tag in ("td", "th"):
            self.tables[-1][-1].append("")
        elif tag == "a":
            self.links.append(a["href"] or "")

    def handle_endtag(self, tag: str) -> None:
        assert self.open.pop() == tag

    def handle_data(self, data: str) -> None:
        self.text += data
        if "td" in self.open or "th" in self.open:
            self.tables[-1][-1][-1] += data

    def questions(self) -> list[tuple[dict[str, list[str]], dict[str, Any]]]:
        """Each pair's table, by its row labels, with the form right under it."""
        return [({r[0]: r[1:] for r in self.tables[f["tables"] - 1]}, f) for f in self.forms
                if f["action"] == "/answer" and "change_to" not in f["fields"]]  # fmt: skip

    def details(self) -> dict[str, dict[str, Any]]:
        """The form of each detail to fill in, by its question's id."""
        return {f["fields"]["id"]: f for f in self.forms if "change_to" in f["fields"]}

    def form(self, action: str) -> dict[str, Any]:
        """The one form with this button."""
        (f,) = [f for f in self.forms if f["action"] == action]
        return f


class Person:
    def __init__(self, app: page.App) -> None:
        self.app = app
        app.origin = ORIGIN
        self.headers = {"host": ORIGIN.removeprefix("http://")}
        r = self.get(f"/start?key={app.link}")
        assert (r.status, r.headers["Location"]) == (303, "/")
        self.headers["cookie"] = r.headers["Set-Cookie"].split(";")[0]

    def get(self, target: str = "/") -> page.Reply:
        return self.app.handle("GET", target, self.headers, b"")

    def see(self, target: str = "/") -> Seen:
        r = self.get(target.split("#")[0])
        assert r.status == 200, r.body
        return Seen(r.body.decode())

    def post(self, target: str, fields: dict[str, str] | bytes, kind: str = FORM, **headers: str) -> page.Reply:
        body = fields if isinstance(fields, bytes) else urlencode(fields).encode()
        return self.app.handle("POST", target, {**self.headers, "origin": ORIGIN, "content-type": kind} | headers,
                               body)  # fmt: skip

    def press(self, form: dict[str, Any], value: str = "", **typed: str) -> page.Reply:
        """Press the button of this value, or a form's only button, with what was typed into its boxes."""
        named = {next(n for n, v, _ in form["buttons"] if v == value): value} if value else {}
        return self.post(form["action"], {**form["fields"], **typed, **named})

    def choose(self, files: dict[str, bytes], **fields: str) -> page.Reply:
        kind, body = upload(files, fields)
        return self.post("/files", body, kind)

    def approved(self, *, skip: Collection[int] = (), back: str = "") -> Seen:
        """The manager's part, once a cleanup is ready: ask them, send them the page, and paste what they answer."""
        with manager.quick():
            assert self.press(self.see().form("/review/ask"), by="Ray Pike").status == 303
        page = self.get("/review/request").body.decode("ascii")
        r = self.post("/review/answer", {"answer": manager.answer(page, skip=skip, back=back)})
        assert r.status == 303, r.body
        return self.see()

    def wait(self) -> Seen:
        """Until the work in the background is over, then the page after it."""
        while self.app.work.running():
            time.sleep(0.001)
        return self.see()


def upload(files: dict[str, bytes], fields: dict[str, str], mark: str = "----made-up-7d1") -> tuple[str, bytes]:
    body = b"".join(b"--" + mark.encode() + b'\r\nContent-Disposition: form-data; name="files"; filename="'
                    + n.encode() + b'"\r\nContent-Type: text/csv\r\n\r\n' + d + b"\r\n" for n, d in files.items())
    body += b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                     for k, v in fields.items())
    return f"multipart/form-data; boundary={mark}", body + f"--{mark}--\r\n".encode()


def decisions(path: Path) -> dict[str, str]:
    """The answers in the file, by the record that goes, read without the code under test."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        return {r["merge_record_id"]: r["decision"] for r in csv.DictReader(f)}
