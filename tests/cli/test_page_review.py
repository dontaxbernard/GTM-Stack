"""The page's step where the manager says yes: asked from the page, answered by email or at this computer, and nothing
to look over before that. Made-up records only."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack.cli import page
from gtm_stack.crm_writeback import desk, review_page
from tests.cli.page_browser import Person, Seen
from tests.cli.test_page_clean import Business, refused
from tests.cli.test_page_files import brought
from tests.crm_writeback import manager


@pytest.fixture
def biz(tmp_path: Path) -> Business:
    return Business(tmp_path)


def ready(biz: Business, *said: str, **details: str) -> Seen:
    """Ready to look over, and the manager not asked yet."""
    biz.answer(*said, **details)
    biz.p.press(biz.p.see().form("/plan"))
    return biz.p.wait()


def ask(p: Person, action: int = 0) -> str:
    """Make the request, and the page it makes."""
    with manager.quick():
        assert p.press([f for f in p.see().forms if f["action"] == "/review/ask"][action], by="Ray Pike").status == 303
    return p.get("/review/request").body.decode("ascii")


def reply(p: Person, text: str) -> page.Reply:
    return p.post("/review/answer", {"answer": text})


def test_the_manager_is_asked_before_anything_can_be_looked_over(biz: Business) -> None:
    seen = ready(biz, "yes", "yes", c5="Las Vegas")
    assert "Ask Ana Ruiz" in seen.text and "Look over every change" not in seen.text and "/confirm" not in seen.links
    for target in ("/confirm", "/sure"):
        assert refused(biz.p.get(target), 409, "has not been asked about this yet")
    assert refused(biz.p.get("/review/request"), 404, "No request is waiting") and refused(biz.p.get("/review/here"), 404, "No request")
    assert refused(biz.p.press(seen.form("/review/ask"), by="Ray"), 409, "type your full name")
    ask(biz.p)
    seen = biz.p.see()
    assert "Waiting for Ana Ruiz" in seen.text and "Asked by Ray Pike on" in seen.text
    assert refused(biz.p.get("/confirm"), 409, "Ana Ruiz has not answered yet")
    r = biz.p.get("/review/request")
    assert re.fullmatch(r'attachment; filename="merge-request-acme-hubspot-\d{4}-\d\d-\d\d\.html"', r.headers["Content-Disposition"])
    assert reply(biz.p, manager.answer(r.body.decode(), skip=(1,))).status == 303
    assert refused(biz.p.get("/review/request"), 404, "No request is waiting")  # it is answered
    seen = biz.p.see()
    assert "Ana Ruiz approved 1 merge and 1 correction, and skipped 1 merge." in seen.text and "Ana Ruiz approved 1 merge and 1 correction, and skipped 1 merge, on" in seen.text
    assert biz.p.see("/confirm").text.count("merge company '") == 1
    assert biz.p.press(biz.sure("Ray Pike").form("/clean"), phrase="MERGE 1 AND CHANGE 1").status == 303
    biz.p.wait()
    assert biz.sent() == [("1", "2")]


def test_the_email_is_written_for_them_and_says_nothing_about_a_record(biz: Business) -> None:
    ready(biz, "yes")
    ask(biz.p)
    (link,) = [x for x in biz.p.see().links if x.startswith("mailto:")]
    said = parse_qs(urlsplit(link).query, strict_parsing=True)
    assert said["subject"] == ["Can you approve 1 merge in our HubSpot?"]
    body = said["body"][0]
    assert body.startswith("Hi Ana,") and body.endswith("Ray Pike") and "Alder" not in body


def test_only_corrections_are_asked_about_in_other_words(biz: Business) -> None:
    ready(biz, "no", "no", c5="Las Vegas")
    page_ = ask(biz.p)
    (link,) = [x for x in biz.p.see().links if x.startswith("mailto:")]
    assert "approve%201%20correction%20in" in link and "found%20details%20to%20correct%20in" in link
    assert reply(biz.p, manager.answer(page_)).status == 303 and "approved 1 correction." in biz.p.see().text
    assert "Values that change" in biz.p.see("/confirm").text


def test_what_is_pasted_wrong_is_told_and_can_be_pasted_again(biz: Business) -> None:
    ready(biz, "yes")
    good = manager.answer(ask(biz.p))
    for text, why in (("", "no answer in that"), ("Sure!", "no answer in that"), (good[:-9], "cut off or changed")):
        assert refused(reply(biz.p, text), 409, why)
    old, good = good, manager.answer(ask(biz.p))  # asked again: the page sent before stops counting
    assert refused(reply(biz.p, old), 409, "answer to another request")
    assert reply(biz.p, good).status == 303
    assert refused(reply(biz.p, good), 409, "already answered this")


def test_sent_back_shows_why_and_starts_over(biz: Business) -> None:
    ready(biz, "yes", "yes")
    assert reply(biz.p, manager.answer(ask(biz.p), back="<b>Birch</b> is two firms")).status == 303
    seen = biz.p.see()
    assert "Ana Ruiz sent this back: <b>Birch</b> is two firms" in seen.text and "Look over" not in seen.text
    assert refused(biz.p.get("/confirm"), 409, "sent this back")
    biz.answer("yes", "no")
    biz.p.press(biz.p.see().form("/plan"))
    assert "Ask Ana Ruiz" in biz.p.wait().text
    assert "Look over every change" in biz.p.approved().text


def test_a_manager_at_this_computer_answers_on_the_same_page(biz: Business) -> None:
    ready(biz, "yes")
    sent = ask(biz.p)
    assert "/review/here" in biz.p.see().links
    r = biz.p.get("/review/here")
    here, rules = r.body.decode("ascii"), r.headers["Content-Security-Policy"]
    assert review_page.shown_in(here) == review_page.shown_in(sent) and 'id="here"' not in sent
    assert '<form id="here" method="post" action="/review/answer">' in here and 'name="answer"' in here
    assert "form-action 'self'" in rules and "frame-ancestors 'none'" in rules and "'unsafe" not in rules
    assert here.count("Content-Security-Policy") == 1 and rules.split("; frame")[0] in here
    assert reply(biz.p, manager.answer(here)).headers["Location"] == "/"
    assert "Look over every change" in biz.p.see().text


def test_the_request_outlives_the_page_being_closed(biz: Business) -> None:
    """A manager may take days to answer."""
    ready(biz, "yes", "yes")
    code = manager.answer(ask(biz.p))
    biz.start()
    before = biz.work.ready
    seen = biz.p.see()
    assert before is None and "Waiting for Ana Ruiz" in seen.text and biz.work.ready
    assert reply(biz.p, code).status == 303
    biz.start()
    assert "Look over every change" in biz.p.see().text
    biz.p.press(biz.sure().form("/clean"), phrase="MERGE 2")
    biz.p.wait()
    assert len(biz.sent()) == 2
    biz.start()
    assert "Ana Ruiz approved" not in biz.p.see().text  # it is done: nothing of it waits
    assert biz.work.asked("hubspot") is None and biz.work.ready is None


def test_a_request_about_other_answers_is_not_picked_up_again(biz: Business) -> None:
    ready(biz, "yes", "yes")
    code = manager.answer(ask(biz.p))
    biz.answer("no")
    assert "Waiting for" not in biz.p.see().text
    assert refused(reply(biz.p, code), 409, "get it ready again")
    biz.start()
    assert "Waiting for" not in biz.p.see().text


def test_a_plan_with_a_yes_that_cannot_be_merged_says_so_again_after_closing(biz: Business) -> None:
    biz.fake.links["2"]["companies"] = ["1"]
    ready(biz, "yes", "yes")
    ask(biz.p)
    biz.start()
    biz.p.see()
    assert biz.work.ready is not None and biz.work.ready.blocked[0][0] == "2 into 1"


def test_a_manager_nobody_named_is_asked_for(biz: Business) -> None:
    with biz.desk.conn() as conn:
        conn.execute("UPDATE integrations SET settings = replace(settings, 'Ana Ruiz', '')")
    biz.answer("yes")
    biz.p.press(biz.p.see().form("/plan"))
    assert "name who may approve a cleanup first" in biz.p.wait().text.lower() and biz.work.ready is None


def test_who_approved_what_is_on_a_page_and_in_a_file(biz: Business) -> None:
    assert "/approvals" in biz.p.see().links and "Nothing was asked or changed yet" in biz.p.see("/approvals").text
    ready(biz, "yes", "yes")
    reply(biz.p, manager.answer(ask(biz.p), skip=(1,)))
    biz.p.press(biz.sure("Ray Pike").form("/clean"), phrase="MERGE 1")
    biz.p.wait()
    (table,) = biz.p.see("/approvals").tables
    assert [r[1:3] + r[4:] for r in table[1:]] == [
        ["approved", "Ana Ruiz", "Ray Pike", "merged"], ["skipped", "Ana Ruiz", "Ray Pike", table[2][5]],
        ["passcode set", "Ana Ruiz", "", ""]]  # fmt: skip
    r = biz.p.get("/approvals/file")
    assert r.status == 200 and r.body.count(b"\n") == 4 and b"approvals.csv" in r.headers["Content-Disposition"].encode()


def test_files_have_no_manager(tmp_path: Path) -> None:
    p = brought(tmp_path)
    assert "/approvals" not in p.see().links
    for target in ("/approvals", "/approvals/file", "/review/request", "/review/here"):
        assert refused(p.get(target), 400, "no manager is asked")
    for target in ("/review/ask", "/review/answer"):
        assert refused(p.post(target, {"by": "Ray Pike", "answer": "x"}), 400, "no manager is asked")


def test_a_request_whose_file_is_gone_can_be_made_again(biz: Business) -> None:
    ready(biz, "yes")
    ask(biz.p)
    assert biz.work.ready is not None
    (biz.work.folder("hubspot") / "runs" / biz.work.ready.run_id / desk.REQUEST).unlink()
    assert refused(biz.p.get("/review/request"), 404, "No request is waiting")
    assert "id=\"data\"" in ask(biz.p)
