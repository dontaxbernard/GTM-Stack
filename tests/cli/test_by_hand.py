"""The LinkedIn and phone steps a person does by hand, from the CSV file to the totals per version, with bad rows and
wrong log entries planted."""

import csv
import hashlib
import io
import json
import subprocess
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import connections as ig
from gtm_stack import email_sending as mail
from gtm_stack.cli import by_hand as cli
from gtm_stack.cli import campaign_metrics, connect, outbound_send
from gtm_stack.crm import person_ids, sync
from gtm_stack.data import lifecycle
from gtm_stack.data.sample_data import email_hash
from gtm_stack.email_sending import health
from gtm_stack.outbound import by_hand, metrics, own_copy, pitch
from tests.cli.test_csv_outreach import ALLOW, leads, load, plan, send, world
from tests.cli.test_outbound_send import ENV, NOW, Fake, db, later, sent_to
from tests.cli.test_per_lead_copy import EMAILS, HEADER, Row
from tests.cli.test_per_lead_copy import lead as email_lead

COPY = EMAILS + """
[test]
name = "opener"
column = "Test Version"

[after]
days = 3

[linkedin]
column = "LinkedIn Note"
profile = "LinkedIn Profile"

[phone]
column = "Call Notes"
number = "Phone"
"""
CALLS = {"GTM_CALLS_MODE": "live"}


def phone(name: str) -> str:
    """Each lead's own: two people with one number count as one person when either asks to stop."""
    n = int(hashlib.sha256(name.encode()).hexdigest(), 16)
    return f"({201 + n % 700}) 555-01{n // 700 % 100:02d}"


def lead(name: str, version: str = "A", **more: str) -> Row:
    return email_lead(name, version) | {
        "Contact Name": f"{name.title()}son Rep",
        "LinkedIn Note": f"Hi, a note for {name.title()}.", "LinkedIn Profile": f"https://www.linkedin.com/in/{name}-rep/",
        "Call Notes": f"Ask {name.title()} about vans.", "Phone": phone(name)} | more  # fmt: skip


def sheet(*rows: Row) -> str:
    out = io.StringIO()
    w = csv.DictWriter(out, list(dict.fromkeys((*HEADER, *(k for r in rows for k in r)))))
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


def hand(out: Path, *args: str, tty: bool = True, env: dict[str, str] | None = None) -> tuple[int, str]:
    said: list[str] = []
    code = cli.main(["--tenant", "acme", "--out", str(out), *args], env=env or {}, say=said.append,
                    interactive=lambda: tty)  # fmt: skip
    return code, "\n".join(said)


def show(out: Path, *args: str, **kw: Any) -> tuple[int, str]:
    return hand(out, "list", "--copy", str(out / "emails.toml"), *args, **kw)


def log(out: Path, event: str, *who: str, channel: str = "linkedin", on: int | None = None) -> tuple[int, str]:
    day = [] if on is None else ["--on", (NOW - timedelta(days=on)).strftime("%Y-%m-%d")]
    return hand(out, "log", event, *(f"rep@{w}.example" for w in who), "--channel", channel, *day, env=CALLS)


def ready(out: Path, *rows: Row, copy: str = COPY) -> str:
    world(out, sheet(*rows), copy=copy)
    code, text = plan(out, *ALLOW)
    assert code == 0, text
    return text


def totals(out: Path, ref: str) -> dict[str, dict[str, int]]:
    conn = db(out)
    found = metrics.totals(conn, "acme", ref, datetime.now(UTC))
    conn.close()
    assert found["campaign_ref"] == ref
    return {a.pop("arm_ref"): a for a in found["arms"]}


def mark(out: Path, *events: str, provider: str = "gmail") -> None:
    conn = db(out)
    with conn:
        for e in events:
            ig.log_event(conn, "acme", provider, e)
    conn.close()


def emailed(out: Path, *names: str) -> None:
    """Notes sent four days ago, then the first emails today."""
    show(out)
    assert log(out, "sent", *names, on=4)[0] == 0
    hand(out, "checked")
    plan(out, *ALLOW)
    code, text, _ = send(out, answer=f"yes {len(names)}")
    assert code == 0, text


def test_a_note_is_listed_logged_and_starts_the_wait_for_the_first_email(tmp_path: Path) -> None:
    text = ready(tmp_path, lead("birch"), lead("cedar", "B"))
    assert "waiting for their LinkedIn note: 2" in text and leads(tmp_path) == [] and "left out" not in text
    code, text = show(tmp_path)
    assert code == 0 and "2 LinkedIn notes to send, 0 calls to make" in text and "calls are off" in text
    assert "Profile: https://www.linkedin.com/in/birch-rep/\nEmail (for the log): rep@birch.example\n\nHi, a note" in text
    assert "test opener version B" in text and "log sent <email>" in text and "check:" not in text
    assert log(tmp_path, "sent", "birch", on=2) == (0, "  1: sent recorded")
    assert log(tmp_path, "sent", "birch") == (0, "  1: sent was already recorded")
    assert "1 LinkedIn notes" in show(tmp_path)[1]
    assert "3 days have not passed since its LinkedIn note" in plan(tmp_path, *ALLOW)[1]
    hand(tmp_path, "undo", "sent", "rep@birch.example")
    log(tmp_path, "sent", "birch", on=3)
    assert "1 leads" in plan(tmp_path, *ALLOW)[1]
    code, text, fake = send(tmp_path, answer="yes 1")
    assert code == 1 and "got a LinkedIn note" in text and fake.sent == []
    assert "LinkedIn marked checked" in hand(tmp_path, "checked")[1]
    code, text, fake = send(tmp_path, answer="yes 1")
    assert code == 0 and sent_to(fake) == ["rep@birch.example"]


def test_a_scheduled_run_shows_counts_and_no_one(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    _code, text = show(tmp_path, tty=False)
    assert "1 LinkedIn notes" in text and "at a terminal" in text and "Birch" not in text and "linkedin.com" not in text
    assert "never on your list" in log(tmp_path, "sent", "birch")[1]  # nobody saw the text, so nobody sent it


def test_a_day_holds_so_many_notes(tmp_path: Path) -> None:
    ready(tmp_path, *(lead(n) for n in ("birch", "cedar", "dune")))
    show(tmp_path, "--limit", "2")
    text = show(tmp_path, "--limit", "2")[1]
    assert "2 LinkedIn notes" in text and "1 more notes wait: at most 2" in text
    log(tmp_path, "sent", *[n for n in ("birch", "cedar", "dune") if f"rep@{n}.example" in text])
    assert "0 LinkedIn notes" in show(tmp_path, "--limit", "2")[1] and "1 LinkedIn notes" in show(tmp_path)[1]


def test_calls_are_off_until_a_person_turns_them_on(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    args = ("log", "no-answer", "rep@birch.example", "--channel", "phone")
    assert show(tmp_path)[0] == 0
    code, text = hand(tmp_path, *args)
    assert code == 1 and "calls are off" in text
    code, text = show(tmp_path, env=CALLS)
    assert "1 calls to make" in text and f"Phone: {phone('birch')}" in text and "Ask Birch about vans." in text
    for ago in (3, 2):
        assert log(tmp_path, "no-answer", "birch", channel="phone", on=ago)[0] == 0
    assert "1 calls" in show(tmp_path, env=CALLS)[1]
    log(tmp_path, "no-answer", "birch", channel="phone")
    assert "0 calls" in show(tmp_path, env=CALLS)[1]  # called today, and three times in all
    hand(tmp_path, "undo", "no-answer", "rep@birch.example", "--channel", "phone")
    assert "1 calls" in show(tmp_path, env=CALLS)[1]
    log(tmp_path, "meeting", "birch", channel="phone")
    assert totals(tmp_path, "opener:phone")["A"] == {"contacted": 1, "calls": 3, "connects": 1, "meetings": 1,
                                                     "unsubscribes": 0}  # fmt: skip


def test_a_stop_on_the_phone_is_a_call_that_was_answered(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"), lead("cedar"))
    show(tmp_path, env=CALLS)
    assert hand(tmp_path, "log", "stop", "rep@birch.example", "--channel", "phone")[0] == 0  # taken with calls off
    log(tmp_path, "no-answer", "cedar", channel="phone")
    assert totals(tmp_path, "opener:phone")["A"] == {"contacted": 2, "calls": 2, "connects": 1, "meetings": 0,
                                                     "unsubscribes": 1}  # fmt: skip


@pytest.mark.parametrize("event", ["replied", "interested", "not-interested", "meeting", "stop"])
@pytest.mark.parametrize("channel", ["linkedin", "phone", "email"])
def test_any_answer_on_any_channel_ends_the_emails(tmp_path: Path, event: str, channel: str) -> None:
    ready(tmp_path, lead("birch"), lead("cedar"))
    show(tmp_path, env=CALLS)
    emailed(tmp_path, "birch", "cedar")
    assert log(tmp_path, event, "birch", channel=channel)[0] == 0
    later(tmp_path, 11)
    code, text, fake = send(tmp_path, "--follow-ups", answer="yes 1")
    assert code == 0 and sent_to(fake) == ["rep@cedar.example"], text
    assert "0 calls" not in show(tmp_path, env=CALLS)[1] and "Ask Birch" not in show(tmp_path, env=CALLS)[1]


def test_an_answer_recorded_while_the_batch_is_open_stops_the_email(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path)
    log(tmp_path, "sent", "birch", on=4)
    hand(tmp_path, "checked")
    plan(tmp_path, *ALLOW)
    said: list[str] = []
    fake = Fake()

    def ask(_: str) -> str:
        log(tmp_path, "replied", "birch")
        return "yes 1"

    args = ["--tenant", "acme", "--crm", "csv", "--out", str(tmp_path)]
    outbound_send.main(args, env=ENV, transport=fake, say=said.append, ask=ask, interactive=lambda: True)
    assert sent_to(fake) == [] and "already answered" in "\n".join(said)


def test_totals_count_people_per_version_and_leave_out_what_nobody_checked(tmp_path: Path) -> None:
    names = [("birch", "A"), ("cedar", "B"), ("dune", "A"), ("fern", "B")]
    ready(tmp_path, *(lead(n, v) for n, v in names))
    assert "nobody in a test" in hand(tmp_path, "results")[1]
    emailed(tmp_path, *(n for n, _ in names))
    assert all(a["contacted"] == 2 and not {"replies", "bounces"} & set(a) for a in totals(tmp_path, "opener:email").values())
    text = hand(tmp_path, "results")[1]
    assert "not counted yet: bounces, replies, positive replies, meetings" in text and "@" not in text
    log(tmp_path, "interested", "birch", channel="email")
    assert log(tmp_path, "replied", "cedar", channel="email") == (0, "  1: replied recorded")
    assert log(tmp_path, "replied", "cedar", channel="email") == (0, "  1: replied was already recorded")
    conn = db(tmp_path)
    health.record(conn, "acme", "gmail", "bounce_hard", address="rep@dune.example")
    conn.close()
    said: list[str] = []
    for name in ("replies-checked", "bounces-checked", "opt-outs-checked"):
        assert connect.run(["--db", str(tmp_path / "warehouse.db"), "--tenant", "acme", name], say=said.append) == 0
    assert "gmail: bounces marked recorded" in said
    got = totals(tmp_path, "opener:email")
    assert got["A"] == {"contacted": 2, "bounces": 1, "replies": 1, "meetings": 0, "unsubscribes": 0}
    log(tmp_path, "not-interested", "cedar", channel="email")  # now every reply is marked
    log(tmp_path, "meeting", "birch", channel="email")
    log(tmp_path, "stop", "fern", channel="email")
    got = totals(tmp_path, "opener:email")
    assert got["A"] == {"contacted": 2, "bounces": 1, "replies": 1, "positive_replies": 1, "meetings": 1,
                        "unsubscribes": 0}  # fmt: skip
    assert got["B"] == {"contacted": 2, "bounces": 0, "replies": 1, "positive_replies": 0, "meetings": 0,
                        "unsubscribes": 1}  # fmt: skip
    log(tmp_path, "accepted", "dune")
    code, text = hand(tmp_path, "results")
    assert code == 0 and "opener:linkedin\n  A: contacted 2, connection requests sent 2, connection requests accepted 1" in text
    conn = db(tmp_path)
    with conn:
        conn.execute("UPDATE integration_events SET at = '2026-01-01T00:00:00Z' WHERE event = ?", (mail.REPLIES_CHECKED,))
    conn.close()
    assert totals(tmp_path, "opener:linkedin")["A"] == {"contacted": 2, "connection_requests_sent": 2}
    assert "replies" not in totals(tmp_path, "opener:email")["A"] and "bounces" in totals(tmp_path, "opener:email")["A"]


def test_a_later_answer_replaces_the_one_before_and_a_mistake_can_be_undone(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path)
    log(tmp_path, "sent", "birch")
    hand(tmp_path, "checked")
    for event, positive, meetings in (("interested", 1, 0), ("not-interested", 0, 0), ("meeting", 1, 1)):
        log(tmp_path, event, "birch")
        a = totals(tmp_path, "opener:linkedin")["A"]
        assert (a["connection_requests_accepted"], a["replies"], a["positive_replies"], a["meetings"]) == (
            1, 1, positive, meetings)  # fmt: skip
    for event, why in (("sent", "undo meeting first"), ("replied", "undo meeting first"), ("stop", "never undone"),
                       ("not-interested", "no not-interested is recorded")):  # fmt: skip
        code, text = hand(tmp_path, "undo", event, "rep@birch.example")
        assert code == 1 and why in text
    for event in ("meeting", "interested", "replied", "accepted"):
        assert hand(tmp_path, "undo", event, "rep@birch.example") == (0, f"  1: {event} taken back")
    assert totals(tmp_path, "opener:linkedin")["A"]["replies"] == 0


# --- planted bad rows and wrong entries ----------------------------------------------------------------------------

BAD_ROWS: dict[str, tuple[Callable[[str], list[Row]], str]] = {
    "opted out in the file": (lambda n: [lead(n, Unsubscribed="yes")], "they opted out in the files"),
    "no LinkedIn address": (lambda n: [lead(n, **{"LinkedIn Profile": ""})], "LinkedIn address is empty"),
    "a company page": (lambda n: [lead(n, **{"LinkedIn Profile": f"https://linkedin.com/company/{n}"})],
                       "not a person's profile"),
    "an empty note": (lambda n: [lead(n, **{"LinkedIn Note": ""})], "its text is empty"),
    "an unfilled name": (lambda n: [lead(n, **{"LinkedIn Note": "Hi {first}"})], "holds { or }"),
    "a note for another company": (lambda n: [lead(n, **{"LinkedIn Note": "Hi, a note for Gooda."})],
                                   "names another company"),
    "one person at two addresses": (lambda n: [lead(n), lead(n, Email=f"other@{n}.example")],
                                    "another person's row has the same LinkedIn profile"),
    "listed twice, two versions": (lambda n: [lead(n, "A"), lead(n, "B")], "its rows disagree"),
    "listed twice, two notes": (lambda n: [lead(n), lead(n, **{"LinkedIn Note": "Hello"})], "its rows disagree"),
    "no version": (lambda n: [lead(n, "")], "is not A or B"),
    "an address at a similar name": (lambda n: [lead(n, Email=f"rep@{n}.test")], "not on its website's domain"),
    "a note that greets someone else": (lambda n: [lead(n, **{"LinkedIn Note": "Hi Goodbson, quick question."})],
                                        "greets another person on the list"),
    "someone else's LinkedIn page": (lambda n: [lead(n, **{"LinkedIn Profile": "linkedin.com/in/goodcson-rep-1a2b"})],
                                     "has another person's name"),
    "an email that greets someone else": (lambda n: [lead(n, **{"Email 2 Body": f"Hello Gooddson,\nstill curious, {n.title()}."})],
                                          "its emails greet another person"),
    "an email that can't be sent": (lambda n: [lead(n, **{"Email 2 Body": ""})], "no subject or body can be empty"),
}  # fmt: skip


def test_every_planted_bad_row_stays_off_the_list_and_every_good_one_is_on_it(tmp_path: Path) -> None:
    good = [f"good{c}" for c in "abcdefghij"]
    planted = {f"bad{'abcdefghijklmnopqrstuvwxyz'[i]}": kind for i, kind in enumerate(BAD_ROWS)}
    rows = {n: BAD_ROWS[kind][0](n) for n, kind in planted.items()}
    said = ready(tmp_path, *(lead(n, "AB"[i % 2]) for i, n in enumerate(good)), *(r for rs in rows.values() for r in rs))
    code, text = show(tmp_path)
    assert code == 0 and "10 LinkedIn notes to send" in text
    assert all(f"Email (for the log): rep@{n}.example" in text for n in good) and "rep@bad" not in text
    out = [x for x in (said + "\n" + text).splitlines() if "left out: " in x]
    for name, kind in planted.items():
        for address in {r["Email"] for r in rows[name]}:
            assert any(email_hash(address)[:16] in x and BAD_ROWS[kind][1] in x for x in out), kind


PEOPLE = ("Ana Ruiz", "Ben Mason", "Benjamin Shour", "David Smith", "David Jones", "José Pérez", "Li Wei", "Mary Ann Cole")


def person(name: str, n: int, **more: str) -> Row:
    first, slug = name.split()[0], name.replace("é", "e").lower().replace(" ", "-")
    return lead(f"firm{'abcdefgh'[n]}", "AB"[n % 2]) | {
        "Contact Name": name, "LinkedIn Note": f"Hi {first}, how do you test emails?",
        "LinkedIn Profile": f"https://www.linkedin.com/in/{slug}-{n}a{n}/"} | more  # fmt: skip


def slid(rows: list[Row], column: str, by: int) -> list[Row]:
    return [r | {column: rows[(i - by) % len(rows)][column]} for i, r in enumerate(rows)]


@pytest.mark.parametrize("by", [1, -1, 3])
@pytest.mark.parametrize("column", ["LinkedIn Note", "LinkedIn Profile"])
def test_a_column_that_slid_lists_no_one(tmp_path: Path, column: str, by: int) -> None:
    rows = [person(name, n) for n, name in enumerate(PEOPLE)]
    ready(tmp_path, *rows)
    text = show(tmp_path)[1]
    assert "8 LinkedIn notes to send" in text and "left out" not in text and "check:" not in text  # as they should be
    load(tmp_path, sheet(*slid(rows, column, by)))
    plan(tmp_path, *ALLOW)
    code, text = show(tmp_path)
    assert code == 0 and "0 LinkedIn notes to send" in text and "a column probably slid" in text and "@" not in text


def test_a_few_texts_that_slid_are_not_lost_in_a_long_list(tmp_path: Path) -> None:
    """Eight notes one row down, on a list of 408 leads with no other note: judged against the notes, not the list."""
    few = [person(name, n) for n, name in enumerate(PEOPLE)]
    moved = [r | {"LinkedIn Note": few[n - 1]["LinkedIn Note"]} for n, r in enumerate(few)]
    rest = [lead(f"quiet{a}{b}") | {"LinkedIn Note": ""} for a in "abcdefghijklmnopqrst" for b in "abcdefghijklmnopqrst"]
    ready(tmp_path, *moved, *rest)
    text = show(tmp_path, "--limit", "100")[1]
    assert "0 LinkedIn notes to send" in text and "slid" in text


@pytest.mark.parametrize("column, channel", [("LinkedIn Profile", "linkedin"), ("Call Notes", "phone")])
def test_a_slide_counts_against_the_rows_that_can_show_one(tmp_path: Path, column: str, channel: str) -> None:
    """Every lead has a note and call notes, but only eight have a page of a named person or are greeted by name."""
    few = [person(name, n, **{"Call Notes": f"Hi {name.split()[0]}, about your emails."}) for n, name in enumerate(PEOPLE)]
    rest = [lead(f"quiet{a}{b}") | {"Contact Name": f"Q{a}{b} Rep" if a > "m" else "", "LinkedIn Note": "Hi there.",
                                      "LinkedIn Profile": f"https://www.linkedin.com/in/{ord(a)}{ord(b)}7/", "Call Notes": "Ask about their emails."}
            for a in "abcdefghijklmnopqrst" for b in "abcdefghijklmnopqrst"]  # fmt: skip
    ready(tmp_path, *slid(few, column, 1), *rest)
    text = show(tmp_path, "--limit", "100", env=CALLS)[1]
    assert f"  {channel}: " in text and "a column probably slid" in text
    assert ("0 LinkedIn notes" if channel == "linkedin" else "0 calls") in text


def test_a_long_list_shows_a_day_of_calls_and_counts_what_it_does_not_name(tmp_path: Path) -> None:
    rows = [person(name, n) for n, name in enumerate(PEOPLE)]
    ready(tmp_path, *rows)
    text = show(tmp_path, "--calls", "3", env=CALLS)[1]
    assert "3 calls to make" in text and "  5 more calls wait: the best 3 are listed (--calls)" in text
    assert text.count("Ask Firm") == 3
    assert "more calls wait" not in show(tmp_path, env=CALLS)[1]


def test_held_notes_are_named_up_to_a_point(tmp_path: Path) -> None:
    n = pitch.NAMED + 2
    (tmp_path / "emails.toml").write_text(COPY, encoding="utf-8")
    copy = own_copy.load(tmp_path / "emails.toml")
    cells = {f"p{i}": {"LinkedIn Note": {"Can we book a call this week?"}} for i in range(n)}
    said: list[str] = []
    pitch.report(copy, cells, {p: f"id-{p}" for p in cells}, said.append, {})
    named = [x for x in said if x.startswith("  contact id-p")]
    assert len(named) == pitch.NAMED and "  2 more contacts: LinkedIn Note: " in "\n".join(said)


def test_one_or_two_wrong_rows_do_not_hold_the_rest(tmp_path: Path) -> None:
    rows = [person(name, n) for n, name in enumerate(PEOPLE)]
    rows[0]["LinkedIn Note"], rows[1]["LinkedIn Note"] = rows[1]["LinkedIn Note"], rows[0]["LinkedIn Note"]
    ready(tmp_path, *rows)
    text = show(tmp_path)[1]
    assert "6 LinkedIn notes to send" in text and text.count("greets another person") == 2 and "slid" not in text


def test_a_name_that_fits_no_one_is_shown_to_check(tmp_path: Path) -> None:
    ready(tmp_path, person("Ana Ruiz", 0, **{"LinkedIn Profile": "linkedin.com/in/ar1984"}),
          person("Michael Cole", 1, **{"LinkedIn Note": "Hey Mike, a question"}),
          person("Dan Vale", 2, **{"Contact Name": ""}))  # fmt: skip
    text = show(tmp_path)[1]
    assert "3 LinkedIn notes to send" in text and text.count("check:") == 3
    assert "check: 1 of them have no name in the files" in text
    assert "doesn't hold this contact's name" in text and "greets a name that isn't this contact's" in text


def test_people_who_answered_or_asked_to_stop_stay_off_the_list(tmp_path: Path) -> None:
    ready(tmp_path, *(lead(n) for n in ("birch", "cedar", "dune", "fern", "gorse")))
    conn = db(tmp_path)
    mail.suppress(conn, "acme", "rep@birch.example")
    health.record(conn, "acme", "gmail", "reply", address="rep@cedar.example")
    health.block_domain(conn, "acme", "dune.example")
    health.record(conn, "acme", "gmail", "bounce_hard", address="rep@fern.example")  # an address, not the person
    conn.close()
    _code, text = show(tmp_path)
    assert "2 LinkedIn notes" in text and "rep@fern.example" in text and "rep@gorse.example" in text
    assert all(w in text for w in ("they asked to stop", "they already answered", "domain is blocked"))


def test_a_version_changed_after_the_note_ends_everything(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch", "A"))
    show(tmp_path)
    load(tmp_path, sheet(lead("birch", "B")))
    plan(tmp_path, *ALLOW)
    assert "check: this was version A when you last saw it" in show(tmp_path)[1]
    log(tmp_path, "sent", "birch", on=4)
    load(tmp_path, sheet(lead("birch", "A")))
    assert "changed after the first contact" in plan(tmp_path, *ALLOW)[1] and leads(tmp_path) == []
    assert "0 LinkedIn notes" in show(tmp_path, env=CALLS)[1] and "0 calls" in show(tmp_path, env=CALLS)[1]


def test_a_version_kept_since_the_list_was_made_is_seen(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch", "A"))
    show(tmp_path)
    conn = db(tmp_path)
    with conn:
        conn.execute("INSERT INTO email_test_versions VALUES ('acme', ?, 'opener', 'B', 'x')",
                     (email_hash("rep@birch.example"),))  # fmt: skip
    conn.close()
    assert "changed after the first contact" in show(tmp_path)[1]
    assert "not counted for a version: its test or version changed" in log(tmp_path, "sent", "birch")[1]
    assert log(tmp_path, "replied", "birch")[0] == 0  # what happened is kept, for no version
    conn = db(tmp_path)
    assert metrics.campaigns(conn, "acme") == []
    conn.close()


WRONG: dict[str, tuple[tuple[str, str, str, int | None], str]] = {
    "a note to someone never listed": (("sent", "nobody", "linkedin", None), "never on your list"),
    "a call to someone never listed": (("no-answer", "nobody", "phone", None), "never on your list"),
    "an answer from someone never contacted": (("replied", "nobody", "email", None), "never on your list or emailed"),
    "accepted with no note sent": (("accepted", "cedar", "linkedin", None), "record it as sent first"),
    "a reply before the note": (("replied", "birch", "linkedin", 9), "before the first contact"),
    "not interested after a meeting": (("not-interested", "birch", "linkedin", None), "undo it first"),
    "a call result on LinkedIn": (("no-answer", "birch", "linkedin", None), "linkedin takes sent, accepted"),
    "a day in the future": (("sent", "birch", "linkedin", -3), "not in the future"),
    "a day long past": (("sent", "birch", "linkedin", 400), "in the past year"),
    "not an address": (("sent", "bi rch", "linkedin", None), "not an email address"),
    "the same meeting twice": (("meeting", "birch", "phone", None), "already recorded on linkedin"),
}


def test_every_planted_wrong_entry_is_refused_and_changes_nothing(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"), lead("cedar"))
    show(tmp_path, env=CALLS)
    log(tmp_path, "sent", "birch", on=4)
    log(tmp_path, "meeting", "birch")

    def everything() -> list[Any]:
        conn = db(tmp_path)
        out = [tuple(r) for t in ("outreach_log", "email_events", "email_test_versions")
               for r in conn.execute(f"SELECT * FROM {t}")]  # fmt: skip
        conn.close()
        return out

    before = everything()
    for kind, ((event, who, channel, on), why) in WRONG.items():
        code, text = log(tmp_path, event, who, channel=channel, on=on)
        assert code == 1 and why in text and "@" not in text, (kind, text)
        assert everything() == before, kind
    code, text = hand(tmp_path, "log", "sent", "rep@birch.example", "--on", "12/31/2026")
    assert code == 1 and "like 2026-12-31" in text


def test_a_stop_is_taken_for_any_address_and_one_bad_one_does_not_lose_the_rest(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    code, text = log(tmp_path, "stop", "nobody", "x y", "birch")
    assert code == 1 and "1: stop recorded" in text and "2: refused: not an email address" in text
    assert "3: stop recorded" in text and text.count("do-not-email") == 2
    assert log(tmp_path, "stop", "stranger", channel="email")[0] == 0
    assert "they already answered" in show(tmp_path)[1]
    conn = db(tmp_path)
    assert conn.execute("SELECT COUNT(*) FROM email_suppressions WHERE reason = 'unsubscribe'").fetchone()[0] == 3
    conn.close()


def test_the_log_itself_refuses_what_it_cannot_take(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    conn = db(tmp_path)
    with pytest.raises(by_hand.NotLogged) as err:
        by_hand.record(conn, "acme", "email", "sent", "rep@birch.example", NOW)
    assert "email takes replied" in str(err.value)
    with pytest.raises(metrics.NoCampaign) as none:
        metrics.totals(conn, "acme", "opener:email", NOW)
    assert "none yet" in str(none.value)
    conn.close()


def test_a_list_needs_a_plan_and_something_to_do_by_hand(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    (tmp_path / "emails.toml").write_text(EMAILS, encoding="utf-8")
    code, text = show(tmp_path)
    assert code == 1 and "no [linkedin] or [phone] table" in text
    plan(tmp_path, *ALLOW)
    (tmp_path / "emails.toml").write_text(COPY, encoding="utf-8")
    code, text = show(tmp_path)
    assert code == 1 and "make a new one" in text


def test_only_calls_or_only_notes_can_be_listed(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch", **{"LinkedIn Note": "x" * 201}), copy=COPY[: COPY.index("[phone]")])
    assert "201 characters; a free LinkedIn account" in show(tmp_path)[1]
    only = EMAILS + COPY[COPY.index("[phone]") :]
    (tmp_path / "emails.toml").write_text(only, encoding="utf-8")
    load(tmp_path, sheet(lead("birch"), lead("cedar", Phone="ask")))
    assert "2 leads" in plan(tmp_path, *ALLOW)[1]
    assert send(tmp_path, answer="yes 2")[0] == 0
    _code, text = show(tmp_path, env=CALLS)
    assert "1 calls to make" in text and "phone: it has no phone number" in text and "test" not in text.split("---")[1]
    assert log(tmp_path, "replied", "birch", channel="phone")[0] == 0
    conn = db(tmp_path)
    assert metrics.campaigns(conn, "acme") == []  # no test, so no campaign to compare
    conn.close()


@pytest.mark.parametrize("copy, why", [
    (COPY.replace("days = 3", 'days = 3\ncolumn = "LinkedIn Note Sent"'), "[after] takes only days"),
    (COPY.replace('profile = "LinkedIn Profile"', ""), "[linkedin] a column and profile"),
    (COPY.replace("[phone]", 'message = " "\n[phone]'), "then maybe message"),
    (COPY.replace("[phone]", "message = 5\n[phone]"), "then maybe message"),
    (COPY.replace('number = "Phone"', ""), "[phone] a column and number"),
    (COPY.replace('"opener"', '"my opener"'), "no spaces"),
    (EMAILS + "\n[after]\ndays = 3\n", "[after] a column and days"),
])  # fmt: skip
def test_an_emails_file_that_cannot_work_by_hand_says_so(tmp_path: Path, copy: str, why: str) -> None:
    (tmp_path / "emails.toml").write_text(copy, encoding="utf-8")
    with pytest.raises(own_copy.BadCopy) as err:
        own_copy.load(tmp_path / "emails.toml")
    assert why in str(err.value)


def test_an_answer_that_fits_no_version_still_ends_the_emails(tmp_path: Path) -> None:
    ready(tmp_path, *(lead(n) for n in ("birch", "cedar", "dune")), copy=EMAILS)
    plan(tmp_path, *ALLOW)
    assert send(tmp_path, answer="yes 3")[0] == 0
    code, text = hand(tmp_path, "log", "replied", "rep@birch.example", "--channel", "phone")  # they called back
    assert code == 0 and "not counted for a version: no list showed their call" in text
    code, text = log(tmp_path, "interested", "cedar")
    assert code == 0 and "no LinkedIn note is recorded as sent" in text
    later(tmp_path, 11)
    assert sent_to(send(tmp_path, "--follow-ups", answer="yes 1")[2]) == ["rep@dune.example"]


def test_an_email_answer_to_a_note_counts_for_no_email(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path)
    assert "no email went to this address" in log(tmp_path, "replied", "birch", channel="email")[1]
    assert "they already answered" in show(tmp_path)[1]
    assert hand(tmp_path, "undo", "replied", "rep@birch.example", "--channel", "email")[0] == 0
    assert "1 LinkedIn notes" in show(tmp_path)[1]


def test_a_mark_made_before_the_last_note_or_long_ago_counts_nothing(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path)
    conn = db(tmp_path)
    with conn:
        ig.log_event(conn, "acme", "linkedin", mail.REPLIES_CHECKED)
        conn.execute("UPDATE integration_events SET at = ?", (sync.iso(NOW - timedelta(minutes=5)),))
    conn.close()
    only = {"contacted": 1, "connection_requests_sent": 1}
    log(tmp_path, "sent", "birch", on=0)  # recorded for today, whose first minute is before the mark
    assert totals(tmp_path, "opener:linkedin")["A"] == only
    hand(tmp_path, "checked")
    assert totals(tmp_path, "opener:linkedin")["A"]["replies"] == 0
    conn = db(tmp_path)
    found = metrics.totals(conn, "acme", "opener:linkedin", datetime.now(UTC) + timedelta(days=8))["arms"][0]
    conn.close()
    assert found == {"arm_ref": "A", **only}


@pytest.fixture
def california(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_days_are_the_ones_on_the_wall_not_utc(tmp_path: Path, california: None) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path, env=CALLS)
    conn = db(tmp_path)
    evening = datetime(2026, 12, 22, 1, 0, tzinfo=UTC)  # 5 PM on the 21st
    who = "rep@birch.example"
    by_hand.record(conn, "acme", "linkedin", "sent", who, evening)
    by_hand.record(conn, "acme", "linkedin", "replied", who, cli._when("2026-12-21", evening))
    for hours in (0, 16):  # the next call is on the next morning, still the 22nd in UTC
        assert by_hand.record(conn, "acme", "phone", "no_answer", who, evening + timedelta(hours=hours)) == "recorded"
    assert by_hand.calls(conn, "acme", email_hash(who)) == ["2026-12-21", "2026-12-22"]
    got = metrics.totals(conn, "acme", "opener:phone", evening)["arms"][0]
    assert got["calls"] == 2 and "sent" in by_hand.rows(conn, "acme", email_hash(who), "linkedin")
    with pytest.raises(by_hand.NotLogged) as err:
        by_hand.record(conn, "acme", "linkedin", "accepted", who, cli._when("2026-12-20", evening))
    assert "before the first contact" in str(err.value)
    # Recorded for a day, a note may have gone out as late as midnight, so it counts toward the limit until then.
    assert by_hand.sent_since(conn, "acme", evening + timedelta(hours=1)) == 1
    conn.close()


def test_a_stop_with_a_mistyped_day_is_still_taken(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    code, text = hand(tmp_path, "log", "stop", "rep@birch.example", "--on", "12/22/2026")
    assert code == 0 and "recorded as of now" in text and "stop recorded" in text
    assert "0 LinkedIn notes" in show(tmp_path)[1]


def test_a_test_name_with_spaces_still_works_for_email(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"), copy=EMAILS + '\n[test]\nname = "my opener"\ncolumn = "Test Version"\n')
    assert send(tmp_path, answer="yes 1")[0] == 0 and totals(tmp_path, "my-opener:email")["A"]["contacted"] == 1


@pytest.mark.parametrize("url, key", [
    ("https://m.linkedin.com/in/Ana-R/", "ana-r"), ("linkedin.com/in/ana-r/en/?x=1", "ana-r"),
    ("https://www.linkedin.com/in/ana-r/detail/contact", None), ("https://evil.example/linkedin.com/in/ana", None),
])  # fmt: skip
def test_a_profile_address_reads_the_same_however_it_is_written(url: str, key: str | None) -> None:
    assert person_ids.profile_key(url) == key


# --- the program the GTM Engine asks ---------------------------------------------------------------------------------


def ask(out: Path, *messages: Any) -> list[Any]:
    said: list[str] = []
    lines = [m if isinstance(m, str) else json.dumps({"jsonrpc": "2.0"} | m) for m in messages]
    assert campaign_metrics.main(["--tenant", "acme", "--db", str(out / "warehouse.db")], lines=lines,
                                 say=said.append) == 0  # fmt: skip
    return [json.loads(x) for x in said]


def call(**args: Any) -> dict[str, Any]:
    return {"id": 1, "method": "tools/call", "params": {"name": "campaign_metrics", "arguments": args}}


def test_the_program_answers_with_counts_only(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"), lead("cedar", "B"))
    show(tmp_path)
    log(tmp_path, "sent", "birch", "cedar")
    log(tmp_path, "interested", "cedar")
    hand(tmp_path, "checked")
    hello, tools, pong, got = ask(
        tmp_path, {"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"method": "notifications/initialized"}, "", {"id": 2, "method": "tools/list"}, {"id": 3, "method": "ping"},
        call(campaign_ref="opener:linkedin"))  # fmt: skip
    assert hello["result"]["protocolVersion"] == "2025-06-18" and pong["result"] == {}
    (tool,) = tools["result"]["tools"]
    assert tool["name"] == "campaign_metrics" and tool["annotations"]["readOnlyHint"] is True
    zero = {"replies": 0, "positive_replies": 0, "meetings": 0, "unsubscribes": 0}
    want = {"campaign_ref": "opener:linkedin", "arms": [
        {"arm_ref": "A", "contacted": 1, "connection_requests_sent": 1, "connection_requests_accepted": 0, **zero},
        {"arm_ref": "B", "contacted": 1, "connection_requests_sent": 1, "connection_requests_accepted": 1, **zero,
         "replies": 1, "positive_replies": 1}]}  # fmt: skip
    assert got["result"]["structuredContent"] == want == json.loads(got["result"]["content"][0]["text"])
    assert got["result"]["isError"] is False
    counts = set(tool["outputSchema"]["properties"]["arms"]["items"]["properties"])
    assert counts >= set(want["arms"][0]) and "delivered" not in counts


def test_the_program_says_what_is_wrong_and_changes_nothing(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path)
    log(tmp_path, "sent", "birch")
    got = ask(tmp_path, "not json", "[" * 100_000, "[]", {"id": 1, "method": "nope"}, {"id": 1, "method": "initialize"},
              {"id": 1, "method": "tools/call", "params": {"name": "delete_everything"}}, call(), call(campaign_ref=5),
              call(campaign_ref="opener:email"), call(campaign_ref="opener:linkedin", tenant="other"))  # fmt: skip
    assert got.pop(2)["error"]["code"] == -32600
    assert [m["error"]["code"] for m in got[:3]] == [-32700, -32700, -32601] and got[4]["error"]["code"] == -32602
    assert got[3]["result"]["protocolVersion"] == campaign_metrics.PROTOCOLS[0]
    assert all(m["result"]["isError"] and "structuredContent" not in m["result"] for m in got[5:])
    assert "there is opener:linkedin" in got[7]["result"]["content"][0]["text"]
    (missing,) = ask(tmp_path / "nowhere", call(campaign_ref="opener:linkedin"))
    assert "no results to read yet" in missing["result"]["content"][0]["text"] and not (tmp_path / "nowhere").exists()


def test_the_launcher_starts_it_for_one_business_and_drops_the_engines_key(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path)
    log(tmp_path, "sent", "birch")
    said: list[str] = []
    path = tmp_path / "metrics"
    args = ["--tenant", "acme", "--db", str(tmp_path / "warehouse.db"), "--launcher", str(path)]
    assert campaign_metrics.main(args, say=said.append) == 0 and said == [f"written: {path.resolve()}"]
    assert path.stat().st_mode & 0o777 == 0o700
    ran = subprocess.run([str(path)], input=json.dumps(call(campaign_ref="opener:linkedin") | {"jsonrpc": "2.0"}) + "\n",
                         capture_output=True, text=True, env={"GTM_SENDING_KEY": "k3y"}, cwd="/", check=True)  # fmt: skip
    assert json.loads(ran.stdout)["result"]["structuredContent"]["arms"][0]["contacted"] == 1
    assert "k3y" not in ran.stdout + ran.stderr
    assert campaign_metrics.main(args, say=said.append) == 1 and "give a new file" in said[-1]


def test_erasing_a_person_erases_their_log(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    show(tmp_path)
    log(tmp_path, "sent", "birch")
    conn = db(tmp_path)
    assert lifecycle.erase_person(conn, "acme", email_hash("rep@birch.example"))["deleted"]["outreach_log"] == 2
    conn.close()


def test_sendgrid_bounces_are_counted_once_its_lists_were_read(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    emailed(tmp_path, "birch")
    conn = db(tmp_path)
    with conn:
        conn.execute("UPDATE email_sends SET provider = 'sendgrid', at = ?", (sync.iso(NOW),))
    conn.close()
    mark(tmp_path, mail.BOUNCES_CHECKED, mail.OPT_OUTS_CHECKED, provider="sendgrid")
    assert totals(tmp_path, "opener:email")["A"] == {"contacted": 1}
    mark(tmp_path, mail.SYNCED, provider="sendgrid")
    assert totals(tmp_path, "opener:email")["A"] == {"contacted": 1, "bounces": 0, "unsubscribes": 0}
