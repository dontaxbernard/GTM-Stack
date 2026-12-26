"""Each lead's own emails and test version, from the CSV file to a fake Gmail, with bad rows planted."""

import csv
import io
import json
import random
import re
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from gtm_stack import outbound
from gtm_stack.cli import outbound_send
from gtm_stack.data.sample_data import email_hash
from gtm_stack.outbound import own_copy
from gtm_stack.quality import dedupe
from tests.cli.test_csv_outreach import ALLOW, leads, load, plan, send, world
from tests.cli.test_csv_outreach import COPY as SHARED
from tests.cli.test_outbound_send import ENV, NOW, Fake, db, later, sent_to

HEADER = ("Company", "Website", "Email", "Unsubscribed", "Test Version", "LinkedIn Note Sent", "Email 1 Subject",
          "Email 1 Body", "Email 2 Subject", "Email 2 Body")  # fmt: skip
EMAILS = """
[[email]]
day = 0
subject_column = "Email 1 Subject"
body_column = "Email 1 Body"

[[email]]
day = 11
subject_column = "email_2 subject"
body_column = "Email 2 Body"
"""
TEST = '\n[test]\nname = "opener"\ncolumn = "Test Version"\n'
AFTER = '\n[after]\ncolumn = "LinkedIn Note Sent"\ndays = 3\n'
COPY = EMAILS + TEST + AFTER
Row = dict[str, str]


def day(ago: int) -> str:
    return (NOW - timedelta(days=ago)).strftime("%Y-%m-%d")


def lead(name: str, version: str = "A", **more: str) -> Row:
    company = name.title()
    opening = f"Hi, a question about {company}, \"the\" team there.\r\n\r\n"  # quotes, commas and lines in one cell
    return dict(zip(HEADER, (company, f"{name}.example", f"rep@{name}.example", "no", version, day(4),
                             f"{company} and vans", opening + "x" * (760 - len(opening)), "One more thought",
                             f"Still curious, {company}."), strict=True)) | more  # fmt: skip


def sheet(*rows: Row) -> str:
    out = io.StringIO()
    w = csv.DictWriter(out, HEADER)
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


def versions(out: Path) -> dict[str, str]:
    conn = db(out)
    kept = {r["to_sha256"]: r["version"] for r in conn.execute("SELECT * FROM email_test_versions")}
    conn.close()
    return kept


def test_each_lead_gets_its_own_two_emails_and_keeps_its_version(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch"), lead("cedar", "b")), copy=COPY)
    code, text = plan(tmp_path, *ALLOW)
    assert code == 0 and "2 contacts, 2 leads" in text and "  test opener: A 1, B 1" in text
    assert {(x["test"], x["version"], len(x["steps"][0]["body"]) > 700) for x in leads(tmp_path)} == {
        ("opener", "A", True), ("opener", "B", True)}  # fmt: skip
    code, text, fake = send(tmp_path, answer="yes 2")
    assert code == 0 and sorted(sent_to(fake)) == ["rep@birch.example", "rep@cedar.example"]
    assert "Subject: Birch and vans\n\nHi, a question about Birch, \"the\" team there.\n\nxx" in text
    assert "test opener version A" in text and "test opener version B" in text
    conn = db(tmp_path)
    stored = [json.loads(r[0]) for r in conn.execute("SELECT lead FROM email_sequences")]
    conn.close()
    assert sorted((x["test"], x["version"]) for x in stored) == [("opener", "A"), ("opener", "B")]
    later(tmp_path, 10)
    assert "nothing to send" in send(tmp_path, "--follow-ups", answer="yes 2")[1]
    later(tmp_path, 11)
    code, text, fake = send(tmp_path, "--follow-ups", answer="yes 2")
    assert code == 0 and len(sent_to(fake)) == 2 and "Subject: One more thought\n\nStill curious, Birch." in text


def five(count: int = 5, last: int = 21) -> tuple[str, str]:
    """An emails file and a sheet for one lead with `count` emails of its own, the last on day `last`."""
    days = [0, 3, 10, 14, last, last + 1][:count]
    copy = "".join(f'[[email]]\nday = {d}\nsubject_column = "Email {n} Subject"\nbody_column = "Email {n} Body"\n\n'
                   for n, d in enumerate(days, 1))  # fmt: skip
    row = lead("birch") | {f"Email {n} {part}": f"{part} {n} for Birch" for n in range(1, count + 1)
                           for part in ("Subject", "Body")}  # fmt: skip
    out = io.StringIO()
    w = csv.DictWriter(out, list(row))
    w.writeheader()
    w.writerow(row)
    return copy, out.getvalue()


def test_five_emails_each_go_once_on_their_day_and_then_it_ends(tmp_path: Path) -> None:
    copy, rows = five()
    world(tmp_path, rows, copy=copy)
    assert plan(tmp_path, *ALLOW)[0] == 0 and [s["day"] for s in leads(tmp_path)[0]["steps"]] == [0, 3, 10, 14, 21]
    assert "Subject 1 for Birch" in send(tmp_path, answer="yes 1")[1]
    for n, wait in enumerate((3, 7, 4, 7), 2):  # `later` adds up
        later(tmp_path, wait - 1)
        assert "nothing to send" in send(tmp_path, "--follow-ups", answer="yes 1")[1]
        later(tmp_path, 1)
        code, text, fake = send(tmp_path, "--follow-ups", answer="yes 1")
        assert code == 0 and sent_to(fake) == ["rep@birch.example"] and f"Subject: Subject {n} for Birch" in text
    later(tmp_path, 7)
    assert "nothing to send" in send(tmp_path, "--follow-ups", answer="yes 1")[1]


def test_six_emails_or_a_fifth_past_day_28_are_refused(tmp_path: Path) -> None:
    for copy, rows in (five(6), five(5, 29)):
        world(tmp_path, rows, copy=copy)
        code, text = plan(tmp_path, *ALLOW)
        assert code == 1 and "it needs 2 to 5 emails, days rising from 0 to 28 at most" in text
        assert not (tmp_path / "outbound" / "csv").exists()


def test_a_body_between_the_two_limits_is_only_for_a_leads_own_copy(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch", **{"Email 1 Body": "Birch " + "x" * 994})), copy=COPY)
    assert "1 leads" in plan(tmp_path, *ALLOW)[1]
    (tmp_path / "emails.toml").write_text(SHARED.replace("Any thoughts?", "x" * 701), encoding="utf-8")
    code, text = plan(tmp_path, *ALLOW)
    assert code == 1 and "bodies up to 700" in text


def test_a_kept_phrase_goes_through_and_a_long_list_of_held_texts_is_counted(tmp_path: Path) -> None:
    said = ("Let's dive in.", "Here's the thing.")
    rows = [lead(f"firm{'abcdefghijklmnopqrstuvwxyz'[n]}", **{"Email 2 Body": said[n % 2]}) for n in range(24)]
    world(tmp_path, sheet(*rows), copy='wording_ok = ["let\'s dive"]\n' + COPY)
    code, text = plan(tmp_path, *ALLOW)
    assert code == 0 and len(leads(tmp_path)) == 12 and text.count("it sounds like AI: ") == 12
    (tmp_path / "emails.toml").write_text(COPY, encoding="utf-8")
    code, text = plan(tmp_path, *ALLOW)
    assert code == 0 and leads(tmp_path) == [] and text.count("it sounds like AI: ") == 20
    assert "  left out: 4 more: it sounds like AI\n" in text


def test_the_plan_says_what_first_emails_lack_and_how_much_is_the_same(tmp_path: Path) -> None:
    body = "Hi. I saw {0} moved. I started Hazel. You keep your CRM."
    rows = [lead(n, **{"Email 1 Body": body.format(n.title())}) for n in ("birch", "cedar", "elm", "fir", "oak")]
    world(tmp_path, sheet(*rows), copy=COPY)
    text = plan(tmp_path, *ALLOW)[1]
    for part in ("figure from a case or study", "question", "ask for 15 to 20 minutes"):
        assert f"  check: 5 first emails have no {part} (docs/email.md" in text
    assert "  check: 3 sentences of the first email are word for word the same for most people" in text
    assert len(leads(tmp_path)) == 5


NOT_SAFE = "links, email addresses or tabs"
DISAGREE = "its rows disagree on its emails, version, date or website"
OFF_SITE = "its address is not on its website's domain"
OTHER = "its emails name another company on the list"
PLANTED: dict[str, tuple[Callable[[str], list[Row]], str]] = {
    "no version": (lambda n: [lead(n, "")], "its Test Version is not A or B"),
    "version C": (lambda n: [lead(n, "C")], "its Test Version is not A or B"),
    "listed twice, two versions": (lambda n: [lead(n, "A"), lead(n, "B")], DISAGREE),
    "listed twice, two texts": (lambda n: [lead(n), lead(n, **{"Email 2 Body": f"Other text for {n}."})], DISAGREE),
    "another company's email": (lambda n: [lead(n, **{"Email 1 Subject": "Elm", "Email 1 Body": "Hi Elm."})],
                                "must name the company"),
    "another company's first body": (lambda n: [lead(n, **{"Email 1 Body": "Hi Gooda, still at it?"})], OTHER),
    "another company's second body": (lambda n: [lead(n, **{"Email 2 Body": "Still curious, Gooda."})], OTHER),
    "a longer name holding its own": (lambda n: [lead(n, **{"Email 1 Body": f"Hi {n.title()}wood."}
                                                      | {"Email 1 Subject": "Hello"})], "must name the company"),
    "emails split over two rows": (lambda n: [lead(n, **{"Email 2 Subject": "", "Email 2 Body": ""}),
                                              lead(n, **{"Email 1 Subject": "", "Email 1 Body": ""})], DISAGREE),
    "a formula error": (lambda n: [lead(n, **{"Email 2 Body": "#NAME?"})], "no subject or body can be empty"),
    "a date of 9999": (lambda n: [lead(n, **{"LinkedIn Note Sent": "9999-12-31"})], "3 days have not passed"),
    "a date of year 1": (lambda n: [lead(n, **{"LinkedIn Note Sent": "0001-01-01"})], "empty, unclear"),
    "an address at a similar name": (lambda n: [lead(n, Email=f"rep@{n}.test")], OFF_SITE),
    "no website": (lambda n: [lead(n, Website="")], "no website of its own"),
    "a body over the limit": (lambda n: [lead(n, **{"Email 1 Body": n.title() + "x" * 1000})], "bodies up to 1,000"),
    "a long subject": (lambda n: [lead(n, **{"Email 2 Subject": "x" * 71})], "subjects go up to 70"),
    "no second email": (lambda n: [lead(n, **{"Email 2 Body": " "})], "no subject or body can be empty"),
    "a link": (lambda n: [lead(n, **{"Email 2 Body": "See https://elm.example"})], NOT_SAFE),
    "an address": (lambda n: [lead(n, **{"Email 2 Body": "Write to me@elm.example"})], NOT_SAFE),
    "a text that sounds like AI": (lambda n: [lead(n, **{"Email 2 Body": "Here’s the thing."})],
                                   'it sounds like AI: "here\'s the thing"'),
    "one that also waits for its day": (lambda n: [lead(n, **{"Email 2 Body": "Let's dive in."}
                                                        | {"LinkedIn Note Sent": day(2)})], "it sounds like AI"),
    "an unfilled name": (lambda n: [lead(n, **{"Email 1 Body": f"Hi {{first}} at {n.title()}"})], "holds { or }"),
    "note sent two days ago": (lambda n: [lead(n, **{"LinkedIn Note Sent": day(2)})], "3 days have not passed"),
    "no note date": (lambda n: [lead(n, **{"LinkedIn Note Sent": ""})], "date is empty, unclear"),
    "a date that reads two ways": (lambda n: [lead(n, **{"LinkedIn Note Sent": "03/04/2026"})], "empty, unclear"),
}  # fmt: skip


def test_every_planted_bad_row_is_left_out_by_name_and_no_good_one_is(tmp_path: Path) -> None:
    good = [lead(f"good{'abcdefghij'[i]}", "AB"[i % 2]) for i in range(10)]
    planted = {f"bad{'abcdefghijklmnopqrstuvwxyz'[i]}": kind for i, kind in enumerate(PLANTED)}
    world(tmp_path, sheet(*good, *(r for n, kind in planted.items() for r in PLANTED[kind][0](n))), copy=COPY)
    code, text = plan(tmp_path, *ALLOW)
    assert code == 0 and len(leads(tmp_path)) == len(good) and "test opener: A 5, B 5" in text
    counts = json.loads((tmp_path / "outbound" / "csv" / "plan.json").read_text(encoding="utf-8"))["counts"]
    assert counts["copy_failed"] == 9 and counts["held_back"] == 16 and "@" not in text
    out = {line.split("contact csv:")[1][:16]: line for line in text.splitlines() if "left out: " in line}
    assert len(out) == len(planted)
    for name, kind in planted.items():
        address = PLANTED[kind][0](name)[0]["Email"]
        assert PLANTED[kind][1] in out[email_hash(address)[:16]], kind


def test_a_similar_company_on_the_list_is_told_apart() -> None:
    listed = own_copy.Companies(["Birch", "Birch Building Society", "Birch, Inc.", ""])
    assert listed.other(["Hi Birch Building Society."], "Birch")
    assert not listed.other(["Hi Birch Building Society."], "Birch Building Society")
    assert not listed.other(["Birch's vans", "Birch, Inc. again"], "Birch")


def test_company_names_are_found_the_same_way_as_by_one_pattern_of_them_all() -> None:
    """Such a pattern is exact, but takes hours to build for each of 40,000 leads."""
    r, parts = random.Random(5), ("Al", "Al Fox", "Fox", "Fox & Co", "& Co", "&", "(Al)", "Fox-Al", "_x", "Al.", "Co")
    for _ in range(4000):
        names = r.sample(parts, r.randint(1, 6))
        text = "".join(r.choice((*parts, " ", " ", ", ", "x", "\n")) for _ in range(r.randint(0, 8)))
        every = sorted(names, key=len, reverse=True)
        found = re.compile(rf"(?<!\w)(?:{'|'.join(map(re.escape, every))})(?!\w)").findall(text)
        other = any(n != names[0] and not dedupe.same_name(n, names[0]) for n in found)
        assert own_copy.Companies(names).other([text], names[0]) == other, (names, text)


def test_a_plan_is_not_sent_once_the_files_say_something_else(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch")), copy=COPY)
    plan(tmp_path, *ALLOW)
    load(tmp_path, sheet(lead("birch", **{"Email 2 Body": "Corrected."})))
    code, text, fake = send(tmp_path, answer="yes 1")
    assert code == 1 and sent_to(fake) == [] and "the CSV files changed since the outbound plan" in text
    load(tmp_path, sheet(lead("birch")))
    assert send(tmp_path, answer="yes 1")[0] == 0


def test_a_person_who_opted_out_is_not_emailed(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch"), lead("cedar", Unsubscribed="yes")), copy=COPY)
    plan(tmp_path, *ALLOW)
    _code, text, fake = send(tmp_path, answer="yes 1")
    assert sent_to(fake) == ["rep@birch.example"] and "they opted out in the files, on one of their records" in text


def test_a_shifted_address_column_emails_nobody_and_keeps_no_version(tmp_path: Path) -> None:
    good = [lead(f"good{c}", "AB"[i % 2]) for i, c in enumerate("abcdefghijk")]
    shifted = [r | {"Email": good[i - 1]["Email"]} for i, r in enumerate(good)]
    world(tmp_path, sheet(*shifted), copy=COPY)
    _code, text = plan(tmp_path, *ALLOW)
    assert leads(tmp_path) == [] and text.count(OFF_SITE) == len(good) and versions(tmp_path) == {}
    load(tmp_path, sheet(*good))  # once put right, nobody is held to the version of the row they were on
    plan(tmp_path, *ALLOW)
    assert len(leads(tmp_path)) == len(good)


def confirmed(typed: str, row: Row) -> str:
    first, rest = sheet(row).split("\r\n", 1)
    return first + ",Confirmed Email Domain\r\n" + rest.rstrip() + f",{typed}\r\n"


@pytest.mark.parametrize("address, typed, planned", [
    ("rep@mail.birch.example", "", True), ("rep@birch-society.example", "", False),
    ("rep@birch-society.example", "Birch-Society.example", True), ("rep@gmail.com", "@gmail.com", True),
    ("rep@birch-society.example", "yes", False), ("rep@cedar.example", "birch-society.example", False),
])  # fmt: skip
def test_a_person_confirms_another_domain_by_typing_it(tmp_path: Path, address: str, typed: str, planned: bool) -> None:
    world(tmp_path, confirmed(typed, lead("birch", Email=address)), copy=COPY)
    _code, text = plan(tmp_path, *ALLOW)
    assert len(leads(tmp_path)) == planned and (OFF_SITE in text) is not planned
    assert ("its address is on another domain, as confirmed" in text) is (planned and bool(typed)) and "@" not in text


def test_emails_from_columns_need_a_website_column(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch")).replace("Website", "Notes"), copy=COPY)
    code, text = plan(tmp_path, *ALLOW)
    assert code == 1 and "leads.csv has no Website column" in text


def test_a_version_can_change_before_the_first_contact_but_never_after(tmp_path: Path) -> None:
    future = {"LinkedIn Note Sent": day(-1)}
    world(tmp_path, sheet(lead("birch", "A", **future)), copy=COPY)
    plan(tmp_path, *ALLOW)
    assert versions(tmp_path) == {}
    waiting = {"LinkedIn Note Sent": day(0)}  # the note goes out today: from now on the version is kept
    for version in "BA":
        load(tmp_path, sheet(lead("birch", version, **waiting)))
        _code, text = plan(tmp_path, *ALLOW)
    assert list(versions(tmp_path).values()) == ["B"]
    load(tmp_path, sheet(lead("birch", "A")))
    _code, text = plan(tmp_path, *ALLOW)
    assert "its test or version changed after the first contact" in text and leads(tmp_path) == []
    (tmp_path / "emails.toml").write_text(COPY.replace("opener", "other"), encoding="utf-8")  # nor by a new name
    load(tmp_path, sheet(lead("birch", "B")))
    assert "changed after the first contact" in plan(tmp_path, *ALLOW)[1]
    (tmp_path / "emails.toml").write_text(COPY, encoding="utf-8")
    assert "1 leads" in plan(tmp_path, *ALLOW)[1]


def test_without_a_note_date_the_first_email_fixes_the_version(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch")), copy=EMAILS + TEST)
    plan(tmp_path, *ALLOW)
    assert versions(tmp_path) == {}
    assert send(tmp_path, answer="no")[0] == 1 and versions(tmp_path) == {}
    assert send(tmp_path, answer="yes 1")[0] == 0 and list(versions(tmp_path).values()) == ["A"]
    load(tmp_path, sheet(lead("birch", "B")))
    assert "changed after the first contact" in plan(tmp_path, *ALLOW)[1]
    later(tmp_path, 11)
    _code, text, fake = send(tmp_path, "--follow-ups", answer="yes 1")
    assert len(sent_to(fake)) == 1 and "version A" in text  # the sequence keeps the version it began with


def keep(out: Path, version: str) -> None:
    conn = db(out)
    with conn:
        conn.execute("INSERT INTO email_test_versions VALUES ('acme', ?, 'opener', ?, 'x')",
                     (email_hash("rep@birch.example"), version))  # fmt: skip
    conn.close()


def test_a_version_kept_after_the_plan_was_made_stops_the_email(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch")), copy=EMAILS + TEST)
    plan(tmp_path, *ALLOW)
    said: list[str] = []
    fake = Fake()

    def ask(_: str) -> str:
        keep(tmp_path, "B")
        return "yes 1"

    args = ["--tenant", "acme", "--crm", "csv", "--out", str(tmp_path)]
    code = outbound_send.main(args, env=ENV, transport=fake, say=said.append, ask=ask, interactive=lambda: True)
    assert code == 1 and sent_to(fake) == [] and "changed after the first contact" in "\n".join(said)
    _code, text, fake = send(tmp_path, answer="yes 1")
    assert sent_to(fake) == [] and "changed after the first contact" in text and "nothing to send" in text


def test_a_shared_text_can_be_tested_too(tmp_path: Path) -> None:
    world(tmp_path, sheet(lead("birch"), lead("cedar", "")), copy=SHARED + TEST)
    _code, text = plan(tmp_path, *ALLOW)
    (only,) = leads(tmp_path)
    assert (only["version"], only["signal_kind"], len(only["steps"])) == ("A", outbound.LIST, 3)
    assert "its Test Version is not A or B" in text


def test_a_version_and_the_emails_may_be_in_two_files(tmp_path: Path) -> None:
    row = lead("birch")
    world(tmp_path, copy=COPY)
    load(tmp_path, sheet(row | {"Test Version": ""}), more=f"Email,Test Version\nzoe@elm.example\n{row['Email']},b\n,A\n")
    plan(tmp_path, *ALLOW)
    assert [x["version"] for x in leads(tmp_path)] == ["B"]


@pytest.mark.parametrize("header, why", [
    ("Email 2 Text", "no file has a column named Email 2 Body"),
    ("Email 1 body", "leads.csv has two columns named Email 1 Body"),
])  # fmt: skip
def test_columns_that_are_missing_or_doubled_stop_the_plan(tmp_path: Path, header: str, why: str) -> None:
    world(tmp_path, sheet(lead("birch")).replace("Email 2 Body", header), copy=COPY)
    code, text = plan(tmp_path, *ALLOW)
    assert code == 1 and why in text and not (tmp_path / "outbound" / "csv").exists()


@pytest.mark.parametrize("copy, why", [
    (COPY.replace("day = 11", "day = 0"), "it needs 2 to 5 emails"),
    (COPY.replace("day = 11", "day = 29"), "days rising from 0 to 28"),
    (COPY.replace("day = 11", 'day = "11"'), "it needs 2 to 5 emails"),
    (EMAILS[: EMAILS.index("[[email]]", 5)], "it needs 2 to 5 emails"),
    (COPY.replace('body_column = "Email 2 Body"', 'body = "Hi"'), "each with day, subject_column and body_column"),
    (COPY.replace('"opener"', '"a/b"'), "[test] needs a name"),
    (COPY.replace("days = 3", "days = -1"), "[after] a column and days"),
    (COPY.replace("days = 3", "days = 9999999"), "days (0 to 365)"),
    (SHARED + TEST.replace("test", "tests", 1), "it doesn't know tests"),
    (COPY.replace("days = 3", ""), "[after] a column and days"),
    ("test = 5\n" + EMAILS, "[test] needs a name"),
    (COPY.replace("Email 2 Body", "Email 1 Body"), "must be a different one"),
    (COPY.replace("Email 2 Body", "--"), "must be a different one"),
    (COPY.replace("[test]", "[tests]"), "it doesn't know tests"),
])  # fmt: skip
def test_an_emails_file_that_cannot_work_says_what_to_fix(tmp_path: Path, copy: str, why: str) -> None:
    (tmp_path / "emails.toml").write_text(copy, encoding="utf-8")
    with pytest.raises(own_copy.BadCopy) as err:
        own_copy.load(tmp_path / "emails.toml")
    assert why in str(err.value)


def test_a_plan_made_before_versions_existed_can_still_be_sent(tmp_path: Path) -> None:
    world(tmp_path)
    plan(tmp_path, *ALLOW)
    path = tmp_path / "outbound" / "csv" / "plan.json"
    old: Any = json.loads(path.read_text(encoding="utf-8"))
    old["leads"] = [{k: v for k, v in x.items() if k not in ("test", "version")} for x in old["leads"]]
    path.write_text(json.dumps(old), encoding="utf-8")
    assert send(tmp_path, answer="yes 3")[0] == 0


