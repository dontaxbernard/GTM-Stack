"""LinkedIn opens with value: pitchy texts planted among good ones, and how many of each are judged right."""

import pytest

from gtm_stack.outbound import own_copy, pitch
from tests.outbound.pitch_texts import GOOD, HELD_OUT_GOOD, HELD_OUT_PITCHY, ORDINARY, PITCHY

PRODUCTS = ("Birch Router", "Birch")
COPY = own_copy.Copy((), linkedin=("Note", "Profile"), message="Message", products=PRODUCTS)


@pytest.mark.parametrize("text", PITCHY)
def test_a_pitch_is_held(text: str) -> None:
    assert pitch.flags(text, PRODUCTS)


@pytest.mark.parametrize("text", [*GOOD, *ORDINARY])
def test_a_text_that_leads_with_value_is_not(text: str) -> None:
    assert pitch.flags(text, PRODUCTS) == []


@pytest.mark.parametrize("text", [
    "I'd like to connect by phone.", "I'd love to connect live this week.", "Let me know if you'd like a demo.",
    "I'd like to show you something.", "Can you introduce me to your buyer?", "Hope we can connect on a call.",
])  # fmt: skip
def test_a_pitch_in_ordinary_clothes_is_still_held(text: str) -> None:
    assert pitch.flags(text, PRODUCTS)


def test_the_score_on_texts_it_was_not_written_for() -> None:
    """9 of 20 pitches and no false alarm: new wording gets past, which is why the list says to read each text."""
    assert sum(bool(pitch.flags(t, PRODUCTS)) for t in HELD_OUT_PITCHY) >= 9
    assert sum(bool(pitch.flags(t, PRODUCTS)) for t in HELD_OUT_GOOD) == 0


def test_a_first_message_must_ask_something_and_a_note_need_not() -> None:
    text = "Thanks for connecting. Most shops lose leads at the weekend."
    assert pitch.flags(text) == [] and pitch.flags(text, first_message=True) == [pitch.NO_QUESTION]


def test_a_persons_yes_covers_only_the_words_they_typed() -> None:
    note = {"Note": {"Saw your demo day in Reno."}, "Message": set[str]()}
    assert '"demo"' in pitch.held(COPY, note)["Note"]
    assert pitch.held(COPY, note | {own_copy.CHECKED: {"Demo"}}) == {}
    assert pitch.held(COPY, {"Note": {"Demo? It costs $50."}, own_copy.CHECKED: {"demo"}}).keys() == {"Note"}
    assert pitch.held(COPY, {"Message": {"Hello there."}, own_copy.CHECKED: {"no question"}}) == {}
    assert pitch.held(own_copy.Copy(()), note) == {}
