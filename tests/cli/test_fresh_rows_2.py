"""A second set of bad rows, written after the misses in `test_fresh_rows.py` were fixed and scored once: the fairest
score there is for the checks as they stand.

`MISSED` and `HELD` hold what that one run found, and nothing was changed to improve them. Same author as the checks, so
a stranger's files may do worse. (The made-up `none@none` addresses were moved to a reserved ending afterwards.) Don't
tune a rule on this file; if one is, say so here and write a new set.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from gtm_stack.cli import crm_import
from tests.cli import test_fresh_rows as first
from tests.cli import test_planted_rows as known

N = known.N
MISSED: dict[str, dict[str, int]] = {  # how many of the 5 were caught
    "import": {"company: a person's name and address as the name": 0, "company: industry left as the menu's prompt": 0,
               "company: closed down, says the name": 0, "person: at a listed company, linked to none": 0,
               "deal: amount has a letter O for a zero": 0},
    "signal": {}, "email": {"address with a slash": 0, "company is ours, for practice": 2},
    "sign-up": {"someone selling": 2, "someone selling, politely": 2, "scam or junk": 2},
}  # fmt: skip
HELD = 9  # of the buyers below, how many are held back as low interest, and named for a person to read

add, edit, put, lead = known.add, known.edit, known.put, known.lead
IMPORT: dict[str, Callable[[known.Files], list[str]]] = {
    "company: a person's name and address as the name": edit("companies", lambda n, r: r.__setitem__(
        1, f"Ana Ruiz ana{n}@birch.example")),
    "company: website has a typing mistake": edit("companies", lambda _, r: r.__setitem__(2, r[2].replace(".", ".."))),
    "company: name of one letter": edit("companies", put(1, "x")),
    "company: industry left as the menu's prompt": edit("companies", put(3, "Please select")),
    "company: closed down, says the name": edit("companies", lambda _, r: r.__setitem__(1, r[1] + " (OUT OF BUSINESS)")),
    "company: listed twice, words in another order": add("companies", lambda _, r: r.__setitem__(
        1, " ".join(reversed(r[1].split())))),
    "company: headcount below zero, in brackets": edit("companies", put(5, "(40)")),
    "person: address cut off": edit("contacts", lambda _, r: r.__setitem__(1, r[1].split("@")[0] + "@")),
    "person: address of a colleague's machine": edit("contacts", lambda n, r: r.__setitem__(1, f"p{n}@localhost")),
    "person: website for an address": edit("contacts", lambda _, r: r.__setitem__(1, "www." + r[1].split("@")[1])),
    "person: at a listed company, linked to none": edit("contacts", put(3, "")),
    "deal: amount has a letter O for a zero": edit("deals", put(2, "1OOO")),
    "deal: amount of one cent": edit("deals", put(2, "0.01")),
    "deal: dates in the wrong columns": edit("deals", lambda _, r: r.__setitem__(slice(3, 5), ["2026-06-20", "2026-03-05"])),
    "deal: year typed as 0026": edit("deals", put(3, "0026-03-05")),
}  # fmt: skip
SIGNAL: dict[str, Callable[[int], str]] = {
    "source is a search page": lambda n: f"firm{n}.example,2026-11-20,https://google.com/search?q=firm{n}",
    "source is a short link": lambda n: f"firm{n}.example,2026-11-20,https://bit.ly/firm{n}",
    "source is a site one letter off": lambda n: f"firm{n}.example,2026-11-20,https://frm{n}.example/news",
    "date is a year only": lambda n: f"firm{n}.example,2026,https://firm{n}.example/news",
}
EMAIL: dict[str, Callable[[int], str]] = {
    "someone's note in place of an address": lambda n: lead(n, email="ask reception"),
    "address with a slash": lambda n: lead(n, email=f"p{n}/q{n}@firm{n}.example"),
    "asked to be removed, in the opt-out column": lambda n: lead(n, out=("remove", "do not contact", "unsubscribed", "STOP",
                                                                           "true")[n]),
    "company is ours, for practice": lambda n: lead(n, company=("Internal test", "Training account", "Sandbox", "Test 123",
                                                                "Testing company")[n]),
    "address of a list": lambda n: lead(n, email=f"unsubscribe@firm{n}.example"),
}  # fmt: skip
SIGN_UP: dict[str, tuple[str, ...]] = {
    "someone selling": (
        "Our cleaners look after offices all over the city. What would you pay for a weekly visit?",
        "I noticed you don't have a chatbot. I build them for a flat price.",
        "Would a cheaper phone plan interest you? Tell me your current cost.",
        "We publish a trade magazine and have ad space left at a discount.",
        "Need a new logo? See my portfolio and price list."),
    "someone selling, politely": (
        "Hope you are well. I wanted to introduce our translation bureau and share our rates.",
        "Who would be the best person to speak to about your company cars?",
        "I'd love to feature your company in our top 50 list. The fee is small.",
        "We recently helped a firm near you save on energy. Can I send you a quote?",
        "Could we schedule a call to show how our recruiters fill roles faster?"),
    "scam or junk": (
        "Dear sir, I have a business proposal worth 4 million dollars", "Click here to claim your free trial of slimming tea",
        "cheap watches best price", "Make money online fast, no cost to start", "Meet singles in your area tonight"),
    "wrong business": (
        "What time do you open on Sunday?", "I left my umbrella at your office yesterday.",
        "My parcel never came, where is it?", "Do you fix washing machines?", "Can I book a table for four?"),
    "address nobody gave": tuple(f"{a}|Can we see a demo?" for a in (
        "none@none.example", "na@na.example", "noemail@noemail.example", "test@none.example", "unknown@unknown.example")),
}  # fmt: skip
BUYERS = (
    "Hi there, our office has 25 people and we want to know if this would work for us.",
    "Tell me about pricing for a nonprofit.",
    "We met at the trade show. Let's set something up.",
    "I need something that keeps my salespeople from emailing the same person twice.",
    "Who can walk my boss through it?",
    "What's included in the monthly plan?",
    "We're a small bakery chain and we want in.",
    "Can this pull our contacts out of HubSpot?",
    "Please send information to my work address.",
    "Looking at your site and I think this is what we need.",
    "Do I need a developer to set it up?",
    "How do you compare with doing this by hand?",
    "Our follow-up is terrible and we'd like to fix it.",
    "Is there a minimum number of users?",
    "We sell insurance in Texas, 12 agents. What would this run us a month?",
)
STEPS: dict[str, tuple[Mapping[str, object], Mapping[str, object], Callable[[Path, str], int]]] = {
    "import": (IMPORT, first.IMPORT, first.import_caught), "signal": (SIGNAL, first.SIGNAL, first.signal_caught),
    "email": (EMAIL, first.EMAIL, first.email_caught),
    "sign-up": (SIGN_UP, first.SIGN_UP, lambda folder, kind: first.sign_up_caught(folder, SIGN_UP[kind])),
}  # fmt: skip


@pytest.mark.parametrize("step, kind", [(s, k) for s, (kinds, *_) in STEPS.items() for k in kinds])
def test_the_second_fresh_set_scores_what_its_one_run_found(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, kind: str) -> None:  # fmt: skip
    kinds, table, caught = STEPS[step]
    monkeypatch.setitem(table, kind, kinds[kind])
    assert caught(tmp_path, kind) == MISSED[step].get(kind, N)


def test_buyers_who_do_not_ask_for_a_demo_or_a_price(tmp_path: Path) -> None:
    assert first.sign_up_caught(tmp_path, BUYERS) == HELD
    lists = list((tmp_path / "inbound" / "hubspot").rglob("held.jsonl"))
    assert len(lists) == 1 and len(lists[0].read_text(encoding="utf-8").splitlines()) == HELD  # none is lost


def test_the_readme_gives_these_counts() -> None:
    text = (crm_import.ROOT / "README.md").read_text(encoding="utf-8")
    total = sum(len(kinds) for kinds, *_ in STEPS.values()) * N
    missed = sum(N - caught for kinds in MISSED.values() for caught in kinds.values())
    assert f"{total - missed} of {total} second-set bad rows caught" in text
    assert f"{len(BUYERS) - HELD} of {len(BUYERS)} second-set buyers reached a rep" in text
