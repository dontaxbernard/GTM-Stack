"""A manager's yes: what they are shown is what they sign, and nobody else's answer, an old one, a changed one or one to
something else is ever taken for it. Every name and record here is made up."""

from __future__ import annotations

import base64
import hashlib
import json
import random
import sqlite3
from collections.abc import Callable, Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import crm_writeback as wb
from gtm_stack.cli import page_view
from gtm_stack.crm_writeback import review, review_page
from gtm_stack.data import warehouse
from tests.crm_writeback import manager

SEEN = json.loads((Path(__file__).parents[2] / "fixtures" / "review" / "browser-answer.json").read_text(encoding="utf-8"))
ITEMS = [review.Item(("accounts", str(i)), "company", f"Alder {i}", "Birch", "", [("city", "Reno", "Sparks")])
         for i in range(1, 11)]  # fmt: skip


class Office:
    """One business's requests about one run, asked and answered."""

    def __init__(self, tmp: Path) -> None:
        self.conn = warehouse.connect(tmp / "w.db")
        warehouse.migrate(self.conn)
        self.path = tmp / "page.html"

    def ask(self, **over: Any) -> str:
        """The page the manager gets."""
        said: dict[str, Any] = {"seal": "s1", "lists": "l1", "manager": "Ana Ruiz", "asked_by": "Ray Pike", "items": ITEMS,
                                "fixes": [], "where": "HubSpot account 4242", "path": self.path} | over
        with manager.quick():
            review.ask(self.conn, "acme", said.pop("kind", "cleanup"), "hubspot", said.pop("run", "r1"), **said)
        return self.path.read_text(encoding="ascii")

    def hear(self, pasted: str, *, seal: str = "s1", run: str = "r1") -> review.Review:
        with self.conn:
            return review.hear(self.conn, "acme", "cleanup", run, pasted, seal=seal)

    def require(self, *, seal: str = "s1", run: str = "r1") -> review.Review:
        return review.require(self.conn, "acme", "cleanup", run, seal=seal)

    def no(self, why: str, pasted: str, **over: str) -> None:
        """The answer is refused for this reason, and nothing about the request changed."""
        def now() -> list[tuple[Any, ...]]:
            return [tuple(r) for t in ("reviews", "review_managers") for r in self.conn.execute(f"SELECT * FROM {t}")]

        was = now()
        with pytest.raises(wb.WritebackError, match=why):
            self.hear(pasted, **over)
        assert now() == was


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    o = Office(tmp_path)
    yield o
    o.conn.close()


# --- a yes -----------------------------------------------------------------------------------------------------------


def test_a_yes_names_what_was_approved_and_what_was_skipped(office: Office) -> None:
    page = office.ask()
    with pytest.raises(wb.WritebackError, match="Ana Ruiz has not answered yet"):
        office.require()
    r = office.hear(manager.answer(page, skip=(0, 7, 9)))
    assert (r.status, r.skipped, r.approved, r.manager, r.asked_by) == ("approved", [0, 7, 9], 7, "Ana Ruiz", "Ray Pike")
    assert office.require() == r and [r.items[i] for i in r.skipped] == [["accounts", "1"], ["accounts", "8"], ["accounts", "10"]]
    assert r.signed_at == "2026-12-25T18:00:00.000Z" and r.answered_at.endswith("Z")
    with pytest.raises(wb.WritebackError, match="Ana Ruiz already approved this, on 20"):
        office.ask()
    office.no("Ana Ruiz already answered this, on 20", manager.answer(page))  # so a second answer changes nothing


def test_the_answer_a_real_browser_gave_is_read(office: Office) -> None:
    """The page signs in JavaScript and we check in Python. This answer came out of the real page."""
    assert SEEN["script_sha256"] == hashlib.sha256(review_page.SCRIPT.encode()).hexdigest(), (
        "review.js changed: make fixtures/review/browser-answer.json again, as its provenance says")
    shown = json.loads(SEEN["shown"])
    office.ask()
    office.conn.execute("UPDATE reviews SET request_id = ?, shown_sha256 = ?, items = ?", (
        shown["request"], hashlib.sha256(SEEN["shown"].encode()).hexdigest(), json.dumps([["accounts", "x"]] * len(shown["items"]))))
    r = office.hear(SEEN["code"])
    assert (r.status, r.skipped, r.note, r.approved) == ("approved", SEEN["skipped"], SEEN["note"], 8)
    key = office.conn.execute("SELECT key FROM review_managers").fetchone()[0]
    assert key == hashlib.pbkdf2_hmac("sha256", SEEN["passcode"].encode(), bytes.fromhex(shown["salt"]), review.ROUNDS).hex()
    page = review_page.document(SEEN["shown"])  # and the tests' own manager answers just as the browser did
    ours = manager.answer(page, skip=SEEN["skipped"], passcode=SEEN["passcode"], n=SEEN["note"], t=r.signed_at)
    assert ours == SEEN["code"]


@pytest.mark.parametrize("mail", [
    lambda c: f"Hi Ray, see below\r\n\r\n{c}\r\n\r\nAna", lambda c: "\n".join(f"> {c[i:i + 60]}" for i in range(0, len(c), 60)),
    lambda c: "\r\n".join(f"> > {c[i:i + 76]}" for i in range(0, len(c), 76)), lambda c: c.replace(".", ".\u200b"),
    lambda c: f"{c}\n\nOn Friday Ana wrote:\n> {c}"])  # fmt: skip
def test_an_answer_is_read_however_the_email_broke_it(office: Office, mail: Callable[[str], str]) -> None:
    assert office.hear(mail(manager.answer(office.ask(), skip=(3,)))).skipped == [3]


def test_the_last_answer_in_an_email_counts(office: Office) -> None:
    page = office.ask()
    assert office.hear(manager.answer(page) + "\nSorry, this one:\n" + manager.answer(page, skip=(1,))).skipped == [1]


def test_an_older_request_s_answer_in_the_same_email_is_passed_over(office: Office) -> None:
    old = manager.answer(office.ask(), skip=(0,))
    assert office.hear(manager.answer(office.ask(), skip=(2,)) + "\n> " + old).skipped == [2]


def test_what_changes_beside_the_merges_is_shown_and_one_yes_covers_it(office: Office) -> None:
    page = office.ask(items=[], fixes=[{"name": "Cobalt", "field": "city", "before": None, "after": "Reno"}])
    assert manager.shown(page)["fixes"] == [["Cobalt", "city", "", "Reno"]]
    r = office.hear(manager.answer(page))
    assert (r.status, r.approved, r.skipped) == ("approved", 0, [])


# --- what is not one --------------------------------------------------------------------------------------------------


def test_an_answer_is_only_good_for_what_was_asked(office: Office) -> None:
    office.no("nobody was asked about this yet", "GTM-REVIEW")
    with pytest.raises(wb.WritebackError, match="has not been asked about this yet"):
        office.require()
    first = manager.answer(office.ask())
    page = office.ask()  # asked again: only the newest counts
    office.no("the answer to another request", first)
    office.no("changed after your manager was asked", manager.answer(page), seal="s2")
    office.hear(manager.answer(page))
    with pytest.raises(wb.WritebackError, match="this is not what Ana Ruiz approved"):
        office.require(seal="s2")
    other = office.ask(run="r2")
    office.no("the answer to another request", manager.answer(page), run="r2")
    with pytest.raises(wb.WritebackError, match="Ana Ruiz has not answered yet"):
        office.require(run="r2")
    assert office.hear(manager.answer(other), run="r2").run_id == "r2"


def test_a_request_that_was_replaced_is_no_yes(office: Office) -> None:
    office.ask()
    office.conn.execute("UPDATE reviews SET status = 'replaced'")
    with pytest.raises(wb.WritebackError, match="has not been asked about this yet"):
        office.require()


def test_sent_back_says_why_and_approves_nothing(office: Office) -> None:
    r = office.hear(manager.answer(office.ask(), back="Alder 3 is a franchise. " * 40))
    assert (r.status, r.approved, len(r.note)) == ("returned", 0, review.LONGEST_NOTE)
    with pytest.raises(wb.WritebackError, match="Ana Ruiz sent this back"):
        office.require()
    assert office.hear(manager.answer(office.ask())).status == "approved"  # they can be asked again


@pytest.mark.parametrize(("pasted", "why"), [
    ("", "no answer in that"), ("Looks good to me, go ahead!", "no answer in that"),
    ("GTM-REVIEW.abc", "cut off or changed"), ("GTM-REVIEW..END", "cut off or changed")])  # fmt: skip
def test_words_are_no_answer(office: Office, pasted: str, why: str) -> None:
    office.ask()
    office.no(why, pasted)


def _code(text: bytes) -> str:
    return f"GTM-REVIEW.{base64.urlsafe_b64encode(text).decode().rstrip('=')}.{'A' * 43}.END"


@pytest.mark.parametrize("text", [b"\xff\xfe", b"{", b"[]", b'{"r": 1}', b"null"])
def test_an_answer_that_is_no_answer_inside_is_told_apart(office: Office, text: bytes) -> None:
    office.ask()
    office.no("cut off or changed", _code(text))
    office.no("cut off or changed", f"GTM-REVIEW.A.{'A' * 43}.END")  # no base64 has this length


def test_every_single_character_changed_on_the_way_is_noticed(office: Office) -> None:
    """Or the answer still says exactly the same."""
    page = office.ask()
    good = manager.answer(page, skip=(1, 2))
    caught = 0
    for i in range(0, len(good), 3):
        bad = good[:i] + ("B" if good[i] != "B" else "C") + good[i + 1:]
        try:
            with office.conn:
                r = review.hear(office.conn, "acme", "cleanup", "r1", bad, seal="s1")
                assert r.skipped == [1, 2] and i >= len(good) - 5, i  # the signature's last character has 2 unused bits
                raise sqlite3.Error  # undone, for the next one
        except wb.WritebackError:
            caught += 1
        except sqlite3.Error:
            continue
    assert caught >= len(good) // 3 - 1


def test_an_answer_with_the_wrong_parts_is_refused_even_when_signed(office: Office) -> None:
    page = office.ask()
    for d in ("0" * 64, ""):
        office.no("not the one that was sent", manager.answer(page, d=d))
    for a in ("maybe", ""):
        office.no("not the one that was sent", manager.answer(page, a=a))
    for bits in ("", "AA", "AAAA", "AAQ", "AIA", "A"):  # too few, too many, or a merge past the last one
        office.no("cut off or changed", manager.answer(page, s=bits))
    office.no("cut off or changed", manager.answer(page, k="zz"))
    office.no("it was cleared since", manager.answer(page, k="abcd"))


# --- whose answer it is ----------------------------------------------------------------------------------------------


def test_the_first_answer_sets_the_passcode_and_every_other_needs_it(office: Office) -> None:
    page = office.ask()
    assert manager.shown(page)["first"] and manager.shown(page)["set_at"] == ""
    office.hear(manager.answer(page))
    page = office.ask(run="r2")
    assert not manager.shown(page)["first"] and manager.shown(page)["set_at"].startswith("20")
    office.no("not the passcode Ana Ruiz set", manager.answer(page, passcode="another one"), run="r2")
    # A page changed to say it is the first, with a key of its own, is still checked with the one that was set.
    forged = page.replace('"first":false', '"first":true')
    office.no("not the passcode Ana Ruiz set", manager.answer(forged, passcode="another one"), run="r2")
    office.no("not the one that was sent", manager.answer(forged), run="r2")
    assert office.hear(manager.answer(page), run="r2").status == "approved"
    assert manager.PASSCODE not in " ".join(str(tuple(r)) for r in office.conn.execute("SELECT * FROM review_managers"))


def test_two_managers_have_a_passcode_each_and_one_name_is_one_manager(office: Office) -> None:
    office.hear(manager.answer(office.ask()))
    assert not manager.shown(office.ask(run="r2", manager="ana  RUIZ"))["first"]
    assert manager.shown(office.ask(run="r3", manager="Bo Fern"))["first"]


def test_a_forgotten_passcode_is_cleared_and_the_next_page_says_so(office: Office) -> None:
    office.hear(manager.answer(office.ask()))
    waiting = office.ask(run="r2")
    review.clear(office.conn, "acme", "Ana Ruiz")
    office.no("cleared since: send it again", manager.answer(waiting), run="r2")
    page = office.ask(run="r2")
    assert manager.shown(page)["first"] and manager.shown(page)["cleared_at"].startswith("20")
    assert office.hear(manager.answer(page, passcode="a new one"), run="r2").status == "approved"
    events = [r[0] for r in office.conn.execute("SELECT event FROM integration_events WHERE provider = 'review' ORDER BY event_id")]
    assert events == ["passcode set", "passcode cleared", "passcode set"]


@pytest.mark.parametrize("name", ["", "Ray", " Ray \n", "Ray P\u202eike", "Ray " + "x" * 100])
def test_who_asks_gives_a_full_name(office: Office, name: str) -> None:
    with pytest.raises(wb.WritebackError, match="type your full name"):
        office.ask(asked_by=name)
    assert not office.path.exists() and office.conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0


def test_a_page_that_cannot_be_written_leaves_no_request(office: Office, tmp_path: Path) -> None:
    with pytest.raises(OSError):
        office.ask(path=tmp_path / "gone" / "page.html")
    assert review.last(office.conn, "acme", "cleanup", run_id="r1") is None
    assert office.conn.execute("SELECT COUNT(*) FROM review_managers").fetchone()[0] == 0


def test_requests_of_another_kind_are_kept_apart(office: Office) -> None:
    """`kind` is for whatever else will need a yes: its request never counts for a cleanup."""
    page = office.ask(kind="undo", words=review.Words(one="undo", goes="comes back", stays="This one is split", warning="W."))
    assert manager.shown(page)["words"]["one"] == "undo"
    office.no("nobody was asked about this yet", manager.answer(page))
    assert review.last(office.conn, "acme", "undo", crm="hubspot") is not None
    assert review.last(office.conn, "acme", "cleanup", crm="hubspot") is None


# --- the page --------------------------------------------------------------------------------------------------------


def test_nothing_from_a_crm_becomes_part_of_the_page(office: Office) -> None:
    bad = '</script><script>alert(1)</script><!--<img src=x onerror=alert(1)>\u2028"\'&'
    plain = office.ask(items=[])
    page = office.ask(items=[review.Item(("accounts", "1"), bad, bad, bad, bad, [(bad, bad, bad)])], where=bad, asked_by=f"Ray {bad[:60]}",
                      fixes=[{"name": bad, "field": bad, "before": bad, "after": bad}])  # fmt: skip
    data = review_page.shown_in(page)
    assert "<" not in data and page.isascii() and page.count("<") == plain.count("<")
    assert manager.shown(page)["items"][0]["goes"] == bad  # and it is all there, as it was


def test_neighboring_groups_never_share_a_highlight_and_a_group_keeps_its_own() -> None:
    every = review_page.colors(range(1, 40))
    assert [every[g] for g in range(1, 9)] == [0, 1, 2, 3, 4, 5, 0, 1]
    r = random.Random(4)
    for _ in range(500):
        shown = sorted(r.choices(range(1, 60), k=r.randint(0, 40)))  # any filter, and groups of any size
        got = review_page.colors(shown)
        assert got.keys() == set(shown) and set(got.values()) <= set(range(len(review_page.COLORS)))
        assert all(got[a] != got[b] for a, b in pairwise(shown) if a != b)
    assert review_page.colors([1, 7, 13]) == {1: 0, 7: 1, 13: 0}


def test_both_pages_have_the_same_highlights_and_text_can_be_read_on_them() -> None:
    def light(color: str) -> float:
        parts = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = (x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    assert review_page.HIGHLIGHT in review_page.STYLE and review_page.HIGHLIGHT in page_view.CSS
    assert f"const COLORS = {len(review_page.COLORS)}," in review_page.SCRIPT and len(set(review_page.COLORS)) == 6
    for color in review_page.COLORS:
        assert f"--same:{color}" in review_page.HIGHLIGHT
        for ink in ("#141f3a", "#4a5570", "#1c2430", "#a3261d"):  # each color text has on a highlight
            assert (light(color) + 0.05) / (light(ink) + 0.05) >= 4.5, (color, ink)
        assert color not in ("#ffebb8", "#d5f0e2", "#ffdcd5")  # check first, approved, skipped


def test_the_page_may_only_run_its_own_script_and_reach_nothing(office: Office) -> None:
    page = office.ask()
    rules = page.split('Content-Security-Policy" content="')[1].split('"')[0]
    script = page.split("</script><script>")[1].split("</script>")[0]
    want = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
    assert f"script-src 'sha256-{want}'" in rules and "default-src 'none'" in rules and "form-action 'none'" in rules
    assert "http://" not in page and "https://" not in page and "unsafe" not in rules
    for reaches in ("fetch(", "XMLHttpRequest", "sendBeacon", "WebSocket", "innerHTML", "eval(", "import("):
        assert reaches not in review_page.SCRIPT
