"""Texts that sound like AI are held: planted among texts people write, and how many of each are judged right."""

import hashlib
import time
from pathlib import Path

import pytest

from gtm_stack import outbound
from gtm_stack.outbound import humanizer, own_copy, pitch
from tests.outbound.humanizer_texts import AI, HELD_OUT_AI, HELD_OUT_PEOPLE, PEOPLE
from tests.outbound.pitch_texts import GOOD, HELD_OUT_GOOD, ORDINARY

SKILL = Path(__file__).resolve().parents[2] / ".claude" / "skills" / "humanizer"
SHARED = """{top}
[[email]]
day = 0
subject = "A question for {{account}}"
body = "Hi, who fixes the vans at {{account}}? {first}"
[[email]]
day = 3
subject = "Vans"
body = "Any thoughts?"
[[email]]
day = 7
subject = "Last note"
body = "I will leave it here."
"""


@pytest.mark.parametrize("text", AI)
def test_a_text_that_sounds_like_ai_is_held(text: str) -> None:
    assert humanizer.tells(text)


@pytest.mark.parametrize("text", [*PEOPLE, *GOOD, *ORDINARY, *HELD_OUT_GOOD])
def test_a_text_a_person_would_write_is_not(text: str) -> None:
    assert humanizer.tells(text) == []


def test_the_score_on_texts_it_was_not_written_for() -> None:
    """7 of 20 and no false alarm: new wording gets past, which is why the docs say to read each text."""
    assert sum(bool(humanizer.tells(t)) for t in HELD_OUT_AI) >= 7
    assert sum(bool(humanizer.tells(t)) for t in HELD_OUT_PEOPLE) == 0


def test_one_weak_sign_proves_nothing_and_two_hold_the_text() -> None:
    assert humanizer.tells("A robust pump.") == humanizer.tells("A robust, robust pump.") == []
    assert humanizer.tells("A robust pump — seamless too.") == ["p — s", "robust", "seamless"]


def test_the_writer_keeps_a_phrase_and_only_that_phrase() -> None:
    text = "Here's the thing: it's a game changer."
    assert humanizer.tells(text, ["Here’s the thing"]) == ["game changer"]
    assert humanizer.tells("A robust, seamless pump.", ["robust"]) == []
    kept = ["Let's dive into the numbers"]  # a longer phrase doesn't let its parts through elsewhere
    assert humanizer.tells("Let's dive into the numbers.", kept) == [] != humanizer.tells("Let's dive in.", kept)
    assert humanizer.tells("Cutting Edge Robotics is hiring.", ["Cutting Edge Robotics", ""]) == []
    assert humanizer.tells("Birch is new. Birch is big. Birch is far.", ["Birch"]) == []
    assert humanizer.held([text], ["here's the thing", "game changer"]) is None


def test_the_reason_names_the_first_words_and_what_to_do() -> None:
    why = humanizer.held(["Let's dive in.", "At its core, it's a cutting-edge game changer.", "Fine."])
    assert why == ('it sounds like AI: "let\'s dive", "at its core", "game changer" and 1 more. Reword it, or to keep it as '
                   "it is, add those words to wording_ok at the top of the emails file")  # fmt: skip


@pytest.mark.parametrize("role", ["Vice President of Sales", "CEO"])
@pytest.mark.parametrize("kind", outbound.OPENERS)
def test_the_tools_own_emails_pass_and_have_the_parts_of_a_first_email(kind: str, role: str) -> None:
    steps = outbound.write_sequence({"account": "A" * 40, "kind": kind, "role": role})["steps"]
    assert humanizer.held(s[k] for s in steps for k in ("subject", "body")) is None
    assert humanizer.missing(steps[0]["body"]) == [] and len(steps[0]["body"].split("\n\n")) == 5
    assert all(len(s["body"]) <= 700 for s in steps)


def test_which_parts_of_a_first_email_are_missing() -> None:
    assert humanizer.missing(PEOPLE[0]) == []
    assert humanizer.missing("Hello. I have 15 to 20 minutes on Friday.") == ["figure from a case or study", "question"]
    assert humanizer.missing("Do 37% go quiet?") == ["ask for 15 to 20 minutes"]
    assert humanizer.missing("In 2026, is A1 Pumps free for half an hour?") == ["figure from a case or study"]
    assert humanizer.missing("They won $700,000. Is half an hour fine?") == []


@pytest.mark.parametrize(("role", "owner"), [
    ("CEO", True), ("Owner", True), ("Co-Founder", True), ("President", True), ("Managing Partner", True),
    ("VP Sales", False), ("Vice President, Sales", False), ("President of Sales", False), ("Product Owner", False),
    ("Sales President", False), ("Managing Director, Sales", False), ("Executive Assistant to the CEO", False),
    ("Chief Revenue Officer", False), ("", False), (None, False)])  # fmt: skip
def test_whoever_runs_the_company_hears_revenue_and_sales_leaders_hear_reps(role: str | None, owner: bool) -> None:
    for kind, (_, _, for_sales, for_owner, _) in outbound.OPENERS.items():
        body = outbound.write_sequence({"account": "Acme", "kind": kind, "role": role})["steps"][0]["body"]
        assert (for_owner in body, for_sales in body) == (owner, not owner)


@pytest.mark.parametrize("text", [
    "No setup fees, no contract.", "No worries, no rush.", "Gartner research shows 40% of reps miss.",
    "I saw you were excited to announce the Series B.", "That's the real reason I'm writing.",
    "You asked a great question on the panel."])  # fmt: skip
def test_ordinary_sentences_the_review_found_held_go_through(text: str) -> None:
    assert humanizer.tells(text) == []


@pytest.mark.parametrize("text", [
    "Here is the thing.", "Hope this finds you well.", "Leverage AI to boost productivity.", "Great question!",
    "Studies show it works.", "A cutting\u2011edge pump.", "A game\u200b changer."])  # fmt: skip
def test_ai_wording_the_review_got_past_is_held(text: str) -> None:
    assert humanizer.tells(text)


def test_sentences_most_people_would_get_word_for_word() -> None:
    same = [f"Hi {n}. I started Birch. You keep your CRM." for n in "abcde"]
    assert humanizer.shared(same) == 2 and humanizer.shared(same[:4]) == 0
    assert humanizer.shared([f"{n} one. {n} two." for n in "abcde"]) == 0


def write(folder: Path, first: str = "", top: str = "") -> Path:
    path = folder / "emails.toml"
    path.write_text(SHARED.format(first=first, top=top), encoding="utf-8")
    return path


def test_one_text_for_everyone_is_refused_until_it_is_reworded_or_kept(tmp_path: Path) -> None:
    assert own_copy.load(write(tmp_path)).wording_ok == ()
    with pytest.raises(own_copy.BadCopy, match=r"emails\.toml: it sounds like AI: \"here's the thing\""):
        own_copy.load(write(tmp_path, "Here's the thing: vans break."))
    kept = own_copy.load(write(tmp_path, "Here's the thing: vans break.", 'wording_ok = ["Here\'s the thing"]'))
    assert kept.wording_ok == ("Here's the thing",)


@pytest.mark.parametrize("top", ['wording_ok = "robust"', "wording_ok = [1]", 'wording_ok = [" "]', "wording_ok = true"])
def test_wording_ok_must_be_a_list_of_phrases(tmp_path: Path, top: str) -> None:
    with pytest.raises(own_copy.BadCopy, match="wording_ok is a list of the phrases you keep"):
        own_copy.load(write(tmp_path, top=top))


@pytest.mark.parametrize("last", ["", "[linkedin]\nnote_column = \"Note\"\n"])
def test_wording_ok_inside_a_table_is_refused_with_where_to_put_it(tmp_path: Path, last: str) -> None:
    path = write(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + last + 'wording_ok = ["robust"]\n', encoding="utf-8")
    with pytest.raises(own_copy.BadCopy, match="move that line to the top of the file"):
        own_copy.load(path)


def test_linkedin_texts_and_call_notes_are_held_too() -> None:
    copy = own_copy.Copy((), linkedin=("Note", "Profile"), message="Message", second_message="Second", phone=("Call", "No"))
    ai = {"Let's dive in."}
    cells: dict[str, set[str]] = {"Note": {"Book a demo. Let's dive in."}, "Message": {"How are the vans?"}, "Second": ai, "Call": ai}
    held = pitch.held(copy, cells)
    assert held.keys() == {"Note", "Second", "Call"}
    assert held["Note"].startswith("held, since LinkedIn opens with value") and "; it sounds like AI" in held["Note"]
    assert pitch.held(own_copy.Copy((), phone=("Call", "No"), wording_ok=("let's dive",)), cells) == {}
    assert pitch.held(own_copy.Copy((), phone=("Call", "No")), {"Call": {"Hi, Game Changer Co?"}}, "Game Changer Co") == {}


def test_a_very_long_cell_is_read_quickly() -> None:
    start = time.monotonic()
    for piece in ("it's not just ", "no a. ", "-", "in today's a ", "not just a, ", ", ", "15 ", "a. "):
        humanizer.tells(piece * (200_000 // len(piece)))
    assert time.monotonic() - start < 20


def test_the_humanizer_skill_is_an_exact_copy_of_the_one_the_owner_approved() -> None:
    """blader/humanizer at commit 772ddef05eaca885ea74a24eb3ff56c96a200a3b (version 5.0.2). A newer one is a new decision."""
    for name, digest in (("SKILL.md", "c9eeeb780531b412312b4649be974920306daa8676568e1be7ba7fddf33cb5d5"),
                         ("LICENSE", "4ac4810254ab36d45419141aeb8e69bf50652cfafe5b2dab947d06d44e5cbf96")):  # fmt: skip
        assert hashlib.sha256((SKILL / name).read_bytes()).hexdigest() == digest
