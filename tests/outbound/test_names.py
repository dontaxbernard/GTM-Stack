"""Whose text and whose LinkedIn page a row holds, judged by name. Everyone here is made up."""

import pytest

from gtm_stack.outbound import names

KNOWN = names.Names({"ana": {"Ana Ruiz"}, "ben": {"Benjamin Shour"}, "mason": {"Ben Mason"}, "jose": {"Dr. José Pérez, PhD"},
                     "jones": {"David Jones"}, "smith": {"David Smith"}, "li": {"Jo Li"}, "one": {"Cher"}, "none": {"?"}})  # fmt: skip
OTHER, CHECK, FINE = (names.OTHER_TEXT, names.OTHER_PAGE), "check", None


def verdict(found: tuple[str | None, str | None]) -> str | tuple[str, str] | None:
    wrong, check = found
    assert not (wrong and check)
    return OTHER if wrong in OTHER else CHECK if check else FINE


@pytest.mark.parametrize("person, text, want", [
    ("ana", "Hi Ana, a question", FINE), ("ana", "  dear RUIZ,", FINE), ("jose", "Good morning Jose!", FINE),
    ("ben", "Hi Ben, a question", FINE),  # his own short name, though another Ben is listed
    ("ana", "Hi Ben, a question", OTHER), ("ana", "Hello José", OTHER), ("ana", "Hi Cher -", OTHER),
    ("ana", "Hi Zoe,", CHECK), ("ana", "Hi there,", FINE), ("ana", "Hi, a question", FINE), ("ana", "", FINE),
    ("ana", "Saw Ben at the show", FINE), ("none", "Hi Ana,", FINE), ("nobody", "Hi Ana,", FINE),
    ("ana", "Hi Dr. Pérez", FINE),  # a title alone names no one
])  # fmt: skip
def test_a_greeting_is_held_against_the_contacts_name(person: str, text: str, want: str | None) -> None:
    assert verdict(KNOWN.greeting(person, text)) == want


@pytest.mark.parametrize("person, page, want", [
    ("ana", "ana-ruiz-1a2b3c", FINE), ("ana", "aruiz1", FINE), ("ana", "anamruiz", FINE), ("ana", "ar1984", CHECK),
    ("jose", "jos%c3%a9-p%c3%a9rez", FINE), ("one", "cher-official", FINE),
    ("ana", "benjaminshour", OTHER), ("smith", "david-jones-12", OTHER), ("smith", "david-1a2b", FINE),
    ("ana", "jo-livingston", CHECK),  # `Jo Li` is too short to be sure
    ("none", "ana-ruiz", FINE), ("nobody", "ana-ruiz", FINE),
])  # fmt: skip
def test_a_page_is_held_against_the_contacts_name(person: str, page: str, want: str | None) -> None:
    assert verdict(KNOWN.page(person, page)) == want


@pytest.mark.parametrize("strangers, rows, moved", [
    (2, 2, False), (3, 3, True), (3, 150, True), (3, 151, False), (799, 40_000, False), (800, 40_000, True)])  # fmt: skip
def test_how_many_strangers_mean_a_column_moved_grows_with_the_list(strangers: int, rows: int, moved: bool) -> None:
    assert names.slid(strangers, rows) is moved
