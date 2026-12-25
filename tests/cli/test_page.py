"""The page over the commands (`make page`): who it answers, what it shows, and that a press saves what was shown.
Every company here is made up."""

from __future__ import annotations

import ast
import csv
import http.client
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from gtm_stack.cli import crm_import, crm_sync, page
from gtm_stack.cli import page_view as view
from gtm_stack.cli.page_work import KEYS, Work
from gtm_stack.crm import sync
from gtm_stack.crm_writeback import worklist
from tests.cli.page_browser import FORM, ORIGIN, Person, Seen, decisions, upload
from tests.crm import test_crm_connectors as fakes

HEAD = "Record ID,Company name,Company Domain Name,Industry,Number of Employees,Country/Region,Company owner\n"
COMPANIES = (HEAD + "1,Birch Labs,birch.test,Construction,20,United States,Ana Fern\n"
             "2,Birch Labs LLC,www.birch.test,Retail,,United States,\n"
             "3,Cobalt Freight,cobalt.test,Freight,9,United States,Ana Fern\n").encode()  # fmt: skip
ROOT = Path(__file__).resolve().parents[2]


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def app(out: Path, env: dict[str, str] | None = None, **kw: Any) -> page.App:
    return page.App(Work("acme", out, out / "warehouse.db", dict(env or {}), **kw))


def person(tmp_path: Path, env: dict[str, str] | None = None, **kw: Any) -> Person:
    return Person(app(tmp_path / "out", env, **kw))


def read_in(tmp_path: Path, data: bytes = COMPANIES) -> Person:
    p = person(tmp_path)
    assert p.choose({"companies.csv": data}).status == 303
    assert "Done: your files read." in p.wait().text
    return p


def merges(tmp_path: Path, crm: str = "csv") -> Path:
    return tmp_path / "out" / "cleanup" / "acme" / crm / worklist.MERGES


def answered(path: Path) -> list[dict[str, str]]:
    """The list without its answers."""
    with path.open(encoding="utf-8-sig", newline="") as f:
        return [r | {"decision": ""} for r in csv.DictReader(f)]


def many(n: int) -> bytes:
    """n companies, each twice."""
    return (HEAD + "".join(f"{i},Birch {i},birch{i}.test,x,5,US,\n9{i},Birch {i},birch{i}.test,x,5,US,\n"
                           for i in range(100, 100 + n))).encode()  # fmt: skip


# --- who it answers ------------------------------------------------------------------------------------------------


def test_the_link_works_once_and_only_its_browser_gets_in(tmp_path: Path) -> None:
    a = app(tmp_path)
    link = a.link
    p = Person(a)
    assert p.see().text.startswith("GTM Stack")
    stranger = {"host": p.headers["host"]}
    for target in (f"/start?key={link}", "/start?key=", "/start", "/start?key=%C3%A9"):
        r = a.handle("GET", target, stranger, b"")
        assert r.status == 403 and b"already used" in r.body and "Set-Cookie" not in r.headers
    for cookie in ("", "gtm_page=", "gtm_page=wrong", "gtm_page=\xe9", f"other={a.cookie}"):
        r = a.handle("GET", "/", stranger | {"cookie": cookie}, b"")
        assert r.status == 403 and b"another window" in r.body
    # Another program on this computer may have set a cookie of the same name: ours still counts.
    assert a.handle("GET", "/", stranger | {"cookie": f"gtm_page=old; gtm_page={a.cookie}"}, b"").status == 200


@pytest.mark.parametrize("host", ["evil.test", "localhost:8123", "127.0.0.1", "127.0.0.1:9", "", None])
def test_a_request_must_name_this_address(tmp_path: Path, host: str | None) -> None:
    p = person(tmp_path)
    headers = {k: v for k, v in (p.headers | {"host": host}).items() if v is not None}
    assert p.app.handle("GET", "/", headers, b"").status == 403


@pytest.mark.parametrize("origin", ["http://evil.test", "null", "", "http://127.0.0.1:9999", "https://127.0.0.1:8123"])
def test_a_button_pressed_on_another_site_does_nothing(tmp_path: Path, origin: str) -> None:
    p = read_in(tmp_path)
    form = p.see().questions()[0][1]
    r = p.post("/answer", {**form["fields"], "answer": "yes"}, origin=origin)
    assert r.status == 403 and decisions(merges(tmp_path)) == {"csv:2": ""}


def test_unknown_addresses_and_forms_are_refused(tmp_path: Path) -> None:
    p = person(tmp_path)
    for target in ("/nope", "/answer", "/file/merges.csv", "/file/../warehouse.db", "/file/records_to_fix.csv"):
        assert p.get(target).status == 404
    assert p.post("/", {}).status == p.post("/start", {}).status == 404
    assert p.get("http://[/").status == p.get("//evil.test/").status == p.get("/?" + "a=1&" * 30).status == 400
    for body, kind in ((b"a=1", "text/plain"), (b"a=1&a=2", FORM), (b"a=%ff", FORM), (b"\xff", FORM),
                       (b"a=" + b"x" * page.FORM_BYTES, FORM)):  # fmt: skip
        assert p.post("/answer", body, kind).status == 400
    assert p.post("/answer", {"answer": "yes"}).status == 400  # nothing read in yet
    assert p.post("/read", {"crm": "csv"}).status == 400
    q = read_in(tmp_path)
    form = q.see().questions()[0][1]
    assert q.post("/answer", {**form["fields"], "answer": "maybe"}).status == 400


def test_the_page_runs_no_script_and_loads_nothing_from_elsewhere(tmp_path: Path) -> None:
    seen = read_in(tmp_path).see("/?from=csv")
    assert "default-src 'none'" in page.HEADERS["Content-Security-Policy"]
    assert not {"script", "iframe", "img", "style"} & {t for t, _ in seen.tags}
    assert not [a for _, attrs in seen.tags for a in attrs if a.startswith("on") or a == "style"]
    assert all(x.startswith("/") for x in seen.links + [f["action"] for f in seen.forms])


# --- what it shows, and what a press saves ---------------------------------------------------------------------------


def test_files_in_then_one_answer_saved_as_shown(tmp_path: Path) -> None:
    p = read_in(tmp_path)
    seen = p.see()
    assert "3 companies, 0 contacts and 0 deals" in seen.text and "0 of 1 answered" in seen.text
    ((table, form),) = seen.questions()
    assert table["Name"] == ["Birch Labs", "Birch Labs LLC (not kept)", "Birch Labs"]
    assert table["Industry"] == ["construction", "retail (not kept)", "construction"]
    assert table["Employees"] == ["20", "", "20"] and table["Owner"] == ["ana-fern", "", "ana-fern"]
    assert table["Record number"] == ["csv:1", "csv:2", "csv:1"]
    before = answered(merges(tmp_path))
    for said in ("yes", "not sure", "no"):
        r = p.press(form, said)
        assert r.status == 303
        assert decisions(merges(tmp_path)) == {"csv:2": said}
        seen = p.see(r.headers["Location"])
        assert [v for _, v, on in seen.questions()[0][1]["buttons"] if on] == [said]
        assert "1 of 1 answered" in seen.text
    assert answered(merges(tmp_path)) == before  # nothing else in the file moved
    assert stat.S_IMODE(merges(tmp_path).stat().st_mode) & 0o077 == 0


def test_after_an_answer_the_next_open_question_is_shown(tmp_path: Path) -> None:
    p = read_in(tmp_path, many(25))
    seen = p.see()
    assert len(seen.questions()) == 20 and "/?page=2" in seen.links and "Page 1 of 2" in seen.text
    for _ in range(25):
        table, form = next((t, f) for t, f in p.see().questions() if not any(on for *_, on in f["buttons"]))
        to = p.press(form, "yes").headers["Location"]
        assert decisions(merges(tmp_path))[table["Record number"][1].strip()] == "yes"
    assert "25 of 25 answered" in p.see(to).text
    assert to.startswith("/?page=2#q-")  # nothing left: it stays at the last one
    for odd, at in (("0", 1), ("99", 2), ("x", 1), ("9" * 50, 1), ("-1", 1), ("2", 2)):
        assert f"Page {at} of 2" in p.see(f"/?page={odd}").text


def test_an_answer_to_a_pair_that_changed_is_refused(tmp_path: Path) -> None:
    p = read_in(tmp_path)
    form = p.see().questions()[0][1]
    p.choose({"companies.csv": COMPANIES.replace(b"Birch Labs LLC", b"Birch Labs Inc")})
    p.wait()
    r = p.press(form, "yes")
    assert r.status == 409 and b"changed since you opened the page" in r.body
    gone = p.post("/answer", {**form["fields"], "id": "merge company csv:1 csv:404", "answer": "yes"})
    assert gone.status == 409 and decisions(merges(tmp_path)) == {"csv:2": ""}


def test_reading_in_again_keeps_the_answers_to_what_did_not_change(tmp_path: Path) -> None:
    p = read_in(tmp_path, many(3))
    for said in ("no", "yes", "not sure"):
        p.press(next(f for _, f in p.see().questions() if not any(on for *_, on in f["buttons"])), said)
    p.choose({"companies.csv": many(4).replace(b"\n9101,Birch 101,", b"\n9101,Birch 101 LLC,")})
    p.wait()
    assert decisions(merges(tmp_path)) == {"csv:9100": "no", "csv:9101": "", "csv:9102": "not sure", "csv:9103": ""}


def test_overlapping_pairs_are_one_card_that_says_so(tmp_path: Path) -> None:
    data = (HEAD + "1,Birch Labs,birch.test,x,5,US,\n2,Birch Labs,birch.test,,,,\n"
            "3,Birch Labs,birch.example,x,5,US,\n4,Dune,dune.test,,,,\n5,Dune,dune.test,,,,\n").encode()  # fmt: skip
    seen = read_in(tmp_path, data).see()
    assert len(seen.questions()) == 3
    assert [a.get("class") for t, a in seen.tags if t == "div"].count("card g0") == 1
    assert [a.get("class") for t, a in seen.tags if t == "div" and "card" in (a.get("class") or "")] == [
        "card g0", "card g1"] + ["card"] * len(seen.details())  # one color for all of a group, another for the next
    assert [a.get("class") for t, a in seen.tags if t == "table"].count("pairs") == 3
    assert seen.text.count("These records overlap") == 1


def test_the_colors_go_on_over_the_next_page(tmp_path: Path) -> None:
    rows = "".join(f"{2 * i + k},Firm {i},firm{i}.test,,,,\n" for i in range(1, 25) for k in (0, 1))
    p = read_in(tmp_path, (HEAD + rows).encode())
    seen = [a["class"] for n in (1, 2) for t, a in p.see(f"/?page={n}").tags
            if t == "div" and (a.get("class") or "").startswith("card g")]  # fmt: skip
    assert seen == [f"card g{i % 6}" for i in range(24)]
    assert ".pairs :is(td, th):is(:nth-child(2), :nth-child(3)) { background: var(--same); }" in view.CSS


def test_any_chain_of_overlapping_pairs_is_one_card() -> None:
    def cards(*pairs: str) -> list[int]:
        return [len(g) for g in view.groups([worklist.Proposal(x, "merge", "company", x[0], "", "", "",
                                                               merge_record_id=x[1]) for x in pairs])]  # fmt: skip

    assert cards("ab", "cd", "ef", "bc", "df") == [5]
    assert cards("ab", "cd", "ac", "xy", "bd") == [4, 1]


def test_a_list_with_no_duplicates_says_so(tmp_path: Path) -> None:
    seen = read_in(tmp_path, (HEAD + "3,Cobalt,cobalt.test,x,9,US,A\n").encode()).see()
    assert "No duplicates were found." in seen.text and seen.questions() == []


def test_the_records_to_fix_can_be_downloaded(tmp_path: Path) -> None:
    p = read_in(tmp_path)
    assert "/file/records_to_fix.csv" in p.see().links
    r = p.get("/file/records_to_fix.csv")
    assert r.status == 200 and b"csv:2" in r.body and "attachment" in r.headers["Content-Disposition"]
    assert p.get("/style.css").body == view.CSS.encode()


@pytest.mark.parametrize("spoil", ["header", "short", "quote", "bytes", "gone"])
def test_a_list_someone_spoiled_is_never_guessed_at(tmp_path: Path, spoil: str) -> None:
    p = read_in(tmp_path)
    form, path = p.see().questions()[0][1], merges(tmp_path)
    raw = path.read_bytes()
    if spoil == "gone":
        path.unlink()
    else:
        path.write_bytes({"header": raw.replace(b"decision", b"answer"), "short": raw + b"yes\r\n",
                          "quote": raw + b'"', "bytes": raw + b"\xff"}[spoil])
    left = path.read_bytes() if path.exists() else None
    seen = p.see()
    assert "can't be read" in seen.text and "Bring in your customers" in seen.text and seen.questions() == []
    assert p.press(form, "yes").status == 409
    assert (path.read_bytes() if path.exists() else None) == left
    p.choose({"companies.csv": COMPANIES})  # a new read is always the way out
    assert len(p.wait().questions()) == 1


def test_an_answer_typed_in_the_file_shows_and_an_odd_one_does_not_count(tmp_path: Path) -> None:
    p = read_in(tmp_path)
    path = merges(tmp_path)
    raw = path.read_text(encoding="utf-8")
    for typed, count in ((" YES ", 1), ("merge", 0)):
        path.write_text(raw.replace("\n,merge", f"\n{typed},merge"), encoding="utf-8")
        assert f"{count} of 1 answered" in p.see().text


def test_an_answer_waits_for_a_command_that_is_writing_the_list(tmp_path: Path) -> None:
    p = read_in(tmp_path)
    form = p.see().questions()[0][1]
    lock = tmp_path / "out" / "writeback" / "acme" / "csv" / "writeback.lock"
    with sync.lock(lock):
        assert p.press(form, "yes").status == 409
    assert decisions(merges(tmp_path)) == {"csv:2": ""}


def test_a_full_disk_loses_no_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    p = read_in(tmp_path)
    form = p.see().questions()[0][1]
    p.press(form, "no")

    def full(*_: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full)
    r = p.press(form, "yes")
    assert r.status == 500 and b"saved answers were not changed" in r.body and str(tmp_path).encode() not in r.body
    assert decisions(merges(tmp_path)) == {"csv:2": "no"}


# --- text that tries to break out or to lie ---------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "shown"), [
    ("<script>alert(1)</script>", "<script>alert(1)</script>"),
    ("safe\u202egnp.exe", "safe[hidden character 202E]gnp.exe"),
    ("Birch\u200b", "Birch[hidden character 200B]"),
    ("Birch\u3164", "Birch[hidden character 3164]"), ("a\ufe0f", "a[hidden character FE0F]"),
    ("\u2764\ufe0f", "\u2764\ufe0f"), ("a\x00b", "a[hidden character 0]b"), ("\ud800", "[hidden character D800]"),
    ("é & 'co'", "é & 'co'"), (None, ""), (0, "0"),
])  # fmt: skip
def test_text_is_shown_as_it_is_with_hidden_characters_spelled_out(raw: object, shown: str) -> None:
    seen = Seen(view.text(raw))
    assert seen.text == shown and {t for t, _ in seen.tags} <= {"bdi", "span"}


def test_a_long_text_says_that_it_was_cut() -> None:
    assert Seen(view.text("x" * 301)).text == "x" * 300 + " [cut: 301 characters]"
    assert Seen(view.text("x" * 300)).text == "x" * 300


def test_a_formula_guard_is_not_shown_as_part_of_the_name() -> None:
    assert Seen(view.cell("'=1+1")).text == "=1+1"
    assert Seen(view.cell("'Hair by Ana")).text == "'Hair by Ana"


def test_hostile_company_names_stay_text_on_the_whole_page(tmp_path: Path) -> None:
    evil = '"><img src=x onerror=alert(1)>'
    data = COMPANIES.replace(b"Birch Labs LLC", ('"' + evil.replace('"', '""') + '"').encode())
    p = read_in(tmp_path, data)
    seen = p.see()
    assert seen.questions()[0][0]["Name"][1] == evil + " (not kept)"
    assert not [t for t, _ in seen.tags if t == "img"]


# --- bringing customers in --------------------------------------------------------------------------------------------


def test_each_source_shows_only_its_own_boxes(tmp_path: Path) -> None:
    p = person(tmp_path, {"HUBSPOT_TOKEN": "set", "SALESFORCE_CLIENT_ID": "half"})
    boxes = {k: [str(a.get("name")) for t, a in p.see(f"/?from={k}").tags if t in ("input", "select")
                 and a.get("type") != "hidden"] for k in ("hubspot", "salesforce", "csv", "nope")}  # fmt: skip
    assert boxes == {"hubspot": ["HUBSPOT_TOKEN"], "salesforce": list(KEYS["salesforce"]),
                     "csv": ["files", "dates"], "nope": []}  # fmt: skip
    assert "already set up" in p.see("/?from=hubspot").text
    assert "already set up" not in p.see("/?from=salesforce").text


def test_hubspot_is_read_with_the_pasted_key_which_is_then_gone(tmp_path: Path) -> None:
    fake = fakes.hubspot_crm()
    p = person(tmp_path, {"HUBSPOT_TOKEN": "old"}, transport=fake)
    assert p.post("/read", {"crm": "hubspot", "HUBSPOT_TOKEN": f" {fakes.TOKEN} "}).status == 303
    seen = p.wait()
    assert "Done: HubSpot read." in seen.text and "3 companies" in seen.text
    assert {r.headers["Authorization"] for r in fake.sent} == {f"Bearer {fakes.TOKEN}"}
    assert {r.method for r in fake.sent} == {"GET"}
    assert fakes.TOKEN not in repr(vars(p.app.work)) + repr(vars(p.app)) and "Done:" not in p.see().text
    for f in (tmp_path / "out").rglob("*"):
        assert not f.is_file() or fakes.TOKEN.encode() not in f.read_bytes()


def test_a_crm_kept_by_the_schedule_is_brought_up_to_date_not_replaced(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    ran: list[list[str]] = []
    monkeypatch.setattr(sync, "has_history", lambda path, crm: True)

    def kept(args: list[str], **kw: Any) -> int:
        ran.append(args)
        return 1

    monkeypatch.setattr(crm_sync, "main", kept)
    p = person(tmp_path, mapping=tmp_path / "map.toml")
    p.post("/read", {"crm": "salesforce"})
    p.wait()
    assert ran == [["--crm", "salesforce", "--out", str(tmp_path / "out"), "--mapping", str(tmp_path / "map.toml"),
                    "--mode", "full"]]  # fmt: skip


@pytest.mark.parametrize(("fields", "says"), [
    ({"crm": "hubspot"}, "no token given"),
    ({"crm": "salesforce", "SALESFORCE_INSTANCE_URL": "https://evil.test"}, "my.salesforce.com"),
])  # fmt: skip
def test_a_read_that_fails_says_why_and_that_nothing_changed(tmp_path: Path, fields: dict[str, str], says: str) -> None:
    fake = fakes.Fake(lambda path, q: fakes.reply(500, {}))
    p = person(tmp_path, transport=fake)
    p.post("/read", fields)
    seen = p.wait()
    assert says in seen.text and "Nothing in your CRM changed." in seen.text and fake.sent == []


def test_a_crash_in_a_read_is_told_without_its_details(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def crash(*_: Any, **kw: Any) -> int:
        raise KeyError("a customer's name")

    monkeypatch.setattr(crm_import, "main", crash)
    p = person(tmp_path)
    p.choose({"a.csv": COMPANIES})
    text = p.wait().text
    assert "Something went wrong (KeyError)." in text and "customer's name" not in text
    monkeypatch.setattr(crm_import, "main", lambda *_, **kw: 1)  # failed, and gave no reason
    p.choose({"a.csv": COMPANIES})
    assert "not read: something went wrong." in p.wait().text
    monkeypatch.setattr(crm_import, "main", lambda *_, **kw: sys.exit(2))  # as argparse does
    p.choose({"a.csv": COMPANIES})
    assert "Something went wrong (SystemExit)." in p.wait().text


def test_unclear_dates_are_asked_for_in_words(tmp_path: Path) -> None:
    deals = b"Deal ID,Deal Name,Company name,Create Date,Close Date,Deal Stage\n1,A,Birch,03/04/2026,05/06/2026,open\n"
    p = person(tmp_path)
    p.choose({"deals.csv": deals})
    text = p.wait().text
    assert "Choose what such a date means" in text and "--dates" not in text
    p.choose({"deals.csv": deals}, dates="dmy")
    assert "Done:" in p.wait().text


def test_people_part_way_through_need_a_tick_before_they_are_dropped(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    p = read_in(tmp_path)
    assert "end_follow_ups" not in str(p.see("/?from=csv").tags)
    monkeypatch.setattr(crm_import, "part_way", lambda *_: {"hash": "Birch (row 1)"})
    other = COMPANIES.replace(b"\n3,", b"\n7,")
    p.choose({"companies.csv": other})
    while p.app.work.running():
        time.sleep(0.01)
    seen = p.see("/?from=csv")
    assert "tick the box" in seen.text and "IMPORT_ARGS" not in seen.text and "end_follow_ups" in str(seen.tags)
    p.choose({"companies.csv": other}, end_follow_ups="yes")
    assert "Done:" in p.wait().text


def test_only_one_read_at_a_time_and_nothing_else_meanwhile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    go, clock = threading.Event(), Clock()
    monkeypatch.setattr(crm_import, "main", lambda *_, **kw: 0 if go.wait(10) else 1)
    p = person(tmp_path, clock=clock)
    p.post("/read", {"crm": "hubspot"})
    clock.now += page.IDLE_S + 5
    seen = p.see()
    assert "Reading HubSpot" in seen.text and "3605 seconds so far" in seen.text
    assert ("meta", {"http-equiv": "refresh", "content": "2"}) in seen.tags and seen.forms == []
    clock.now += page.IDLE_S + 5
    assert not p.app.done()  # never stops during a read
    for r in (p.post("/read", {"crm": "hubspot"}), p.choose({"a.csv": b"x"}), p.post("/close", {}),
              p.post("/answer", {"answer": "yes"})):  # fmt: skip
        assert r.status == 409
    go.set()
    p.wait()
    assert not p.app.done()


def test_uploads_are_kept_apart_for_the_owner_only(tmp_path: Path) -> None:
    p = read_in(tmp_path)
    p.choose({"companies.csv": many(1)})
    p.wait()
    kept = sorted((tmp_path / "out" / "page-files" / "acme").glob("*/companies.csv"))
    assert {f.read_bytes() for f in kept} == {COMPANIES, many(1)}
    assert all(stat.S_IMODE(f.stat().st_mode) & 0o077 == 0 for f in kept)


@pytest.mark.parametrize(("files", "says"), [
    ({}, "at least one"), ({"list.xlsx": b"PK"}, "save it as CSV"), ({"a.csv": b"1", "x/A.csv": b"2"}, "both named"),
    ({"é.csv": b"1", "e\u0301.csv": b"2"}, "both named"),  # one file on a Mac
])  # fmt: skip
def test_files_it_cannot_take_are_refused(tmp_path: Path, files: dict[str, bytes], says: str) -> None:
    r = person(tmp_path).choose(files)
    assert r.status == 400 and says.encode() in r.body and not (tmp_path / "out" / "page-files").exists()


@pytest.mark.parametrize(("given", "safe"), [
    ("../../etc/passwd.csv", "passwd.csv"), ("C:\\x\\leads.csv", "leads.csv"), (".hidden.csv", "hidden.csv"),
    ("--files.csv", "files.csv"), ("a\x00b.csv", "a-b.csv"), ("..", "file"), ("é list (1).csv", "é list (1).csv"),
    ("x" * 200 + ".csv", "x" * 96 + ".csv"),
])  # fmt: skip
def test_a_file_name_cannot_lead_out_of_its_folder(given: str, safe: str) -> None:
    _, files = page.parts(*upload({given: b"1"}, {}))
    assert files == {safe: b"1"}


def test_an_upload_arrives_byte_for_byte_or_not_at_all() -> None:
    data = b"\r\n--\r\n\r\n\x00\xff----made-up-7d\r\n"
    kind, body = upload({"a.csv": data, "": b""}, {"dates": "mdy"})
    assert page.parts(kind, body) == ({"dates": "mdy"}, {"a.csv": data})
    bad = [(kind, body[:-20]), (kind, b"x" + body), ("text/plain", body), (kind, b""), (kind.replace("7d1", "zz"), body),
           (kind, body.replace(b"\r\n\r\n", b"\r\n")), (kind, body.replace(b"Disposition", b"x"))]  # fmt: skip
    for k, b in bad:
        with pytest.raises(page.Refused, match="can't be read") as err:
            page.parts(k, b)
        assert err.value.status == 400


# --- the program itself -----------------------------------------------------------------------------------------------


def test_it_closes_when_asked_or_after_an_idle_hour(tmp_path: Path) -> None:
    clock = Clock()
    p = person(tmp_path, clock=clock)
    assert not p.app.done()
    clock.now += page.IDLE_S + 1
    assert p.app.done()
    p.see()
    assert not p.app.done()
    assert b"GTM Stack is closed" in p.post("/close", {}).body
    assert not p.app.done()  # its last page still needs the style sheet
    clock.now += page.CLOSING_S + 1
    assert p.app.done()


def test_the_real_server_answers_this_computer_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(page, "CLOSING_S", 0.0)
    opened: list[str] = []
    said: list[str] = []
    run = threading.Thread(target=lambda: page.main(
        ["--tenant", "acme", "--db", str(tmp_path / "w.db"), "--out", str(tmp_path)], env={}, say=said.append,
        show=lambda a: opened.append(a)))  # fmt: skip
    run.start()
    while not opened or len(said) < 2:
        time.sleep(0.01)
    assert opened[0] in said[1]  # no browser opened: the address is given
    host, _, rest = opened[0].removeprefix("http://").partition("/")
    assert host.startswith("127.0.0.1:")

    def ask(method: str, path: str, body: bytes | None = None, **headers: str) -> tuple[int, dict[str, str], bytes]:
        c = http.client.HTTPConnection(host, timeout=5)
        c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
        r = c.getresponse()
        return r.status, dict(r.getheaders()), r.read()

    status, headers, _ = ask("GET", "/" + rest)
    cookie = headers["Set-Cookie"].split(";")[0]
    assert status == 303 and "HttpOnly; SameSite=Strict" in headers["Set-Cookie"]
    status, headers, body = ask("GET", "/", Cookie=cookie)
    assert status == 200 and b"Where are your customers kept?" in body
    assert page.HEADERS.items() <= headers.items() and "Python" not in headers["Server"]
    origin = {"Cookie": cookie, "Origin": f"http://{host}", "Content_Type": FORM}
    assert ask("POST", "/close", b"", Cookie=cookie)[0] == 403
    assert ask("POST", "/answer", b"", Content_Length=str(page.FORM_BYTES + 1), **origin)[0] == 413
    assert ask("POST", "/answer", b"", Content_Length="many", **origin)[0] == 413
    with pytest.raises((http.client.HTTPException, OSError)):  # it hangs up halfway: nothing is done
        c = http.client.HTTPConnection(host, timeout=5)
        c.putrequest("POST", "/close")
        for k, v in {**origin, "Content-Length": "9"}.items():
            c.putheader(k.replace("_", "-"), v)
        c.endheaders(b"abc")
        assert c.sock is not None
        c.sock.shutdown(1)
        c.getresponse()
    assert ask("PUT", "/", Cookie=cookie)[0] == 501
    assert ask("POST", "/close", b"", **origin)[0] == 200
    run.join(20)
    assert not run.is_alive() and said[-1] == "GTM Stack is closed."


def test_a_browser_that_hangs_up_prints_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with page.Server(app(tmp_path)) as server:
        server.handle_error(None, None)
    assert capsys.readouterr() == ("", "")


def test_stopping_it_at_the_terminal_is_quiet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def stop(self: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(page.Server, "handle_request", stop)
    said: list[str] = []
    assert page.main(["--tenant", "acme", "--out", str(tmp_path)], say=said.append, show=lambda a: True) == 0
    assert len(said) == 2


def test_the_file_to_double_click_starts_the_page(tmp_path: Path) -> None:
    to, said = tmp_path / "GTM Stack.command", list[str]()
    args = ["--tenant", "acme", "--out", str(tmp_path / "a b"), "--mapping", str(tmp_path / "m.toml"), "--launcher", str(to)]
    assert page.main(args, say=said.append) == 0
    text = to.read_text()
    assert stat.S_IMODE(to.stat().st_mode) == 0o700 and f"'{tmp_path}/a b'" in text and "m.toml" in text
    assert subprocess.run(["/bin/sh", "-n", str(to)], check=False).returncode == 0
    assert page.main(args, say=said.append) == 1 and "refused" in said[-1]  # never over a file that is there
    to.unlink()
    page.main(["--tenant", "acme", "--launcher", str(to)], say=said.append)
    assert "--mapping" not in to.read_text()


def test_a_business_name_that_could_be_a_path_is_refused(tmp_path: Path) -> None:
    said: list[str] = []
    assert page.main(["--tenant", "../x", "--out", str(tmp_path)], say=said.append) == 1
    assert said == ["refused: bad tenant id"] and not list(tmp_path.iterdir())


def test_only_the_page_listens_and_only_on_this_computer() -> None:
    listens = {"http.server", "socketserver", "webbrowser", "wsgiref", "wsgiref.simple_server"}
    found = {}
    for f in [*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").glob("*.py")]:
        names = {n for node in ast.walk(ast.parse(f.read_text(encoding="utf-8")))
                 for n in ([node.module or ""] if isinstance(node, ast.ImportFrom)
                           else [a.name for a in node.names] if isinstance(node, ast.Import) else [])}  # fmt: skip
        if names & listens:
            found[f.name] = names & listens
    assert found == {"page.py": {"http.server", "webbrowser"}} and page.HOST == "127.0.0.1"
    assert ORIGIN.startswith("http://127.0.0.1:")
