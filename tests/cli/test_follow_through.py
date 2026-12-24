"""Follow-through on every channel: a stop that holds for the same person under a new address, a LinkedIn message after
someone accepts, and follow-ups that go on when a later file leaves people out. Each with planted mistakes."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gtm_stack import email_sending as mail
from gtm_stack.cli import crm_import
from gtm_stack.crm import csv_send, person_ids
from gtm_stack.crm import mapping as fieldmap
from gtm_stack.data import briefs, lifecycle, warehouse
from gtm_stack.data.sample_data import email_hash
from gtm_stack.outbound import by_hand, own_copy, pitch, unfinished
from tests.cli.test_by_hand import CALLS, COPY, hand, lead, log, phone, ready, sheet, show, totals
from tests.cli.test_csv_outreach import ALLOW, load, plan, send
from tests.cli.test_outbound_send import NOW, db, later, sent_to
from tests.cli.test_per_lead_copy import Row

MESSAGE = COPY.replace('profile = "LinkedIn Profile"', 'profile = "LinkedIn Profile"\nmessage = "LinkedIn Message"')
NUMBER = phone("dune")
DIGITS = "".join(ch for ch in NUMBER if ch.isdigit())
PAGE = "https://www.linkedin.com/in/dune-rep/"


def again(**more: str) -> Row:
    """Dune's person in a later file, under a new address, with nothing else the same unless `more` says so."""
    return lead("dune") | {"Email": "new@dune.example", "Phone": "(917) 555-0199",
                           "LinkedIn Profile": "https://linkedin.com/in/dune-rep-2/"} | more  # fmt: skip


def listed(out: Path) -> str:
    code, text = show(out, env=CALLS)
    assert code == 0, text
    return text


def bring_in(out: Path, name: str, *rows: Row, args: tuple[str, ...] = ()) -> tuple[int, str]:
    """Import one file of its own, as the next batch."""
    path = out / f"{name}.csv"
    path.write_text(sheet(*rows), encoding="utf-8")
    said: list[str] = []
    code = crm_import.main(["--crm", "csv", "--out", str(out), "--files", str(path), *args], say=said.append)
    return code, "\n".join(said)


# --- "don't contact me again" holds by phone number and LinkedIn page


@pytest.mark.parametrize("same", [
    {"Phone": NUMBER}, {"Phone": f"+1 {DIGITS}"}, {"Phone": f"1.{DIGITS[:3]}.{DIGITS[3:6]}.{DIGITS[6:]} ext. 12"},
    {"Phone": f"{DIGITS}.0"}, {"Phone": f"(917) 555-0198 / {NUMBER}"}, {"Mobile": NUMBER}, {"Direct Dial": DIGITS},
    {"LinkedIn Profile": PAGE}, {"LinkedIn Profile": "linkedin.com/in/Dune-Rep?utm_source=x"}, {"Person URL": PAGE},
])  # fmt: skip
def test_a_stop_holds_for_the_same_phone_or_page_under_a_new_address(tmp_path: Path, same: Row) -> None:
    ready(tmp_path, lead("birch"), lead("dune"))
    assert "2 calls to make" in listed(tmp_path)
    code, text = log(tmp_path, "stop", "dune", channel="phone")
    assert code == 0 and "and so is anyone with their phone number and LinkedIn page" in text
    load(tmp_path, sheet(lead("birch"), again(**same)))
    assert plan(tmp_path, *ALLOW)[0] == 0
    text = listed(tmp_path)
    assert "1 LinkedIn notes to send, 1 calls to make" in text and "new@dune.example" not in text
    assert f"(leads-row-3): {mail.SAME_PERSON}" in text


def test_someone_else_is_still_listed(tmp_path: Path) -> None:
    ready(tmp_path, lead("dune"))
    listed(tmp_path)
    log(tmp_path, "stop", "dune", channel="phone")
    main_line = {"Company Phone": NUMBER, "Phone Checked On": "2026-12-23"}
    load(tmp_path, sheet(again(**main_line), lead("birch", **main_line)))
    plan(tmp_path, *ALLOW)
    assert "2 LinkedIn notes to send, 2 calls to make" in listed(tmp_path)


def test_a_stop_reaches_emails_already_planned_and_follow_ups(tmp_path: Path) -> None:
    copy = COPY.replace("days = 3", "days = 0")
    ready(tmp_path, lead("birch"), lead("cedar"), lead("dune"), again(Phone=NUMBER), copy=copy)
    listed(tmp_path)
    for address in ("rep@birch.example", "rep@cedar.example", "rep@dune.example", "new@dune.example"):
        assert hand(tmp_path, "log", "sent", address)[0] == 0
    hand(tmp_path, "checked")
    plan(tmp_path, *ALLOW)
    code, text, fake = send(tmp_path, "--skip", "none", answer="yes 4")
    assert code == 1 and fake.sent == []  # no such account: nothing went out
    conn = db(tmp_path)
    mail.suppress(conn, "acme", "rep+x@cedar.example")  # by email, before anything goes out
    conn.close()
    assert "do-not-email" in send(tmp_path)[1]
    log(tmp_path, "stop", "dune", channel="phone")
    code, text, fake = send(tmp_path, answer="yes 1")
    assert code == 0 and sent_to(fake) == ["rep@birch.example"] and mail.SAME_PERSON in text


def test_a_stop_after_the_first_email_ends_the_other_addresss_follow_ups(tmp_path: Path) -> None:
    ready(tmp_path, again(Phone=NUMBER), copy=COPY.replace("days = 3", "days = 0"))
    listed(tmp_path)
    hand(tmp_path, "log", "sent", "new@dune.example")
    hand(tmp_path, "checked")
    plan(tmp_path, *ALLOW)
    assert send(tmp_path, answer="yes 1")[0] == 0
    load(tmp_path, sheet(again(Phone=NUMBER), lead("dune")))
    plan(tmp_path, *ALLOW)
    log(tmp_path, "stop", "dune", channel="phone")
    later(tmp_path, 11)
    code, text, fake = send(tmp_path, "--follow-ups", answer="yes 1")
    assert code == 0 and sent_to(fake) == [] and mail.SAME_PERSON in text


def test_an_opt_out_in_the_file_holds_for_the_same_phone_or_page_too(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch", Unsubscribed="no"), lead("dune", Unsubscribed="yes"),
          again(Phone=NUMBER, Unsubscribed="no"))  # fmt: skip
    text = listed(tmp_path)
    assert "1 LinkedIn notes to send, 1 calls to make" in text
    assert text.count("they opted out in the files") == 2


def test_the_number_column_counts_whatever_it_is_called(tmp_path: Path) -> None:
    copy = COPY.replace('number = "Phone"', 'number = "Office Line"')
    ready(tmp_path, lead("dune", **{"Office Line": NUMBER}), copy=copy)
    listed(tmp_path)
    log(tmp_path, "stop", "dune", channel="phone")
    load(tmp_path, sheet(again(**{"Office Line": NUMBER})))
    plan(tmp_path, *ALLOW)
    assert mail.SAME_PERSON in listed(tmp_path)


def test_a_stop_for_an_address_in_no_file_says_only_the_address_is_known(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch"))
    code, text = log(tmp_path, "stop", "elm", channel="phone")
    assert code == 0 and "No phone number or LinkedIn page of theirs is known" in text
    assert "1 calls" in listed(tmp_path)


def test_a_page_that_slid_in_from_another_row_is_not_remembered(tmp_path: Path) -> None:
    ready(tmp_path, lead("birch", **{"LinkedIn Profile": "https://linkedin.com/in/cedarson-rep"}), lead("cedar"))
    listed(tmp_path)
    conn = db(tmp_path)
    assert by_hand.known(conn, "acme", "rep@birch.example") == ["phone"]
    assert by_hand.known(conn, "acme", "rep@cedar.example") == ["phone", "linkedin"]
    conn.close()


def test_an_erased_person_stays_stopped_under_a_new_address(tmp_path: Path) -> None:
    ready(tmp_path, lead("dune"))
    listed(tmp_path)
    conn = db(tmp_path)
    receipt = lifecycle.erase_person(conn, "acme", email_hash("rep@dune.example"))
    assert receipt["deleted"]["person_ids"] == 2 and receipt["remaining"]["person_ids"] == 0
    conn.close()
    briefs.exclude(tmp_path, email_hash("rep@dune.example"))
    load(tmp_path, sheet(lead("dune"), again(Phone=NUMBER)))  # their old row is still in the file
    plan(tmp_path, *ALLOW)
    assert mail.SAME_PERSON in listed(tmp_path)
    conn = db(tmp_path)
    assert by_hand.known(conn, "acme", "rep@dune.example") == []
    lifecycle.purge_tenant(conn, "acme")
    assert [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("person_ids", "stopped_ids")] == [0, 0]
    conn.close()


def test_ids_are_kept_as_hashes_and_per_business(tmp_path: Path) -> None:
    ready(tmp_path, lead("dune"))
    listed(tmp_path)
    conn = db(tmp_path)
    dump = "\n".join(conn.iterdump())
    assert DIGITS not in dump and "dune-rep" not in dump
    mail.suppress(conn, "other", "rep@dune.example")
    assert not mail.same_person_stopped(conn, "acme", "rep@dune.example")
    mail.suppress(conn, "acme", "rep@dune.example", "hard_bounce")  # a dead address is not a person's stop
    assert not mail.same_person_stopped(conn, "acme", "rep@dune.example")
    conn.close()


@pytest.mark.parametrize("cell, keys", [
    ("(212) 555-0123", {"2125550123"}), ("+1 212 555 0123 x9", {"2125550123"}), ("tel:+12125550123", {"2125550123"}),
    ("+44 20 7946 0958", {"2079460958"}), ("020 7946 0958", {"2079460958"}), ("（212） 555-0123", {"2125550123"}),
    ("555-0123 or 212 555-0124", {"5550123", "2125550124"}), ("555-0123", {"5550123"}), ("030/5550123", {"5550123", "0305550123"}),
    ("212-555-0123, 212-555-0124", {"2125550123", "2125550124"}), ("2026-12-23", set()), ("12/23/2026", set()),
    ("3.03556E+09", set()), ("", set()), ("n/a", set()),
])  # fmt: skip
def test_a_phone_number_is_the_same_however_it_is_written(cell: str, keys: set[str]) -> None:
    assert person_ids.phone_keys(cell) == keys


# --- the LinkedIn message after someone accepts


def with_message(name: str, **more: str) -> Row:
    return lead(name) | {"LinkedIn Message": f"Thanks for connecting. How does {name.title()} plan its routes?"} | more


def test_a_message_is_listed_once_they_accept_until_it_is_logged(tmp_path: Path) -> None:
    ready(tmp_path, with_message("birch"), with_message("cedar"), copy=MESSAGE)
    assert "2 LinkedIn notes to send, 0 messages to people who accepted" in listed(tmp_path)
    code, text = log(tmp_path, "messaged", "birch")
    assert code == 1 and "record accepted first" in text
    log(tmp_path, "sent", "birch", "cedar", on=2)
    assert "0 messages to people who accepted" in listed(tmp_path)
    log(tmp_path, "accepted", "birch", "cedar", on=1)
    text = listed(tmp_path)
    assert "0 LinkedIn notes to send, 2 messages to people who accepted" in text
    assert "--- LinkedIn message 1 of 2: " in text and "How does Birch plan its routes?" in text
    assert "Read the conversation before you send" in text and "log messaged <email>" in text
    assert "a note for" not in text
    assert log(tmp_path, "messaged", "birch") == (0, "  1: messaged recorded")
    assert log(tmp_path, "messaged", "birch") == (0, "  1: messaged was already recorded")
    log(tmp_path, "replied", "cedar")  # an answer takes them off this list as well
    assert "0 messages to people who accepted" in listed(tmp_path)
    assert "undo messaged first" in hand(tmp_path, "undo", "accepted", "rep@birch.example")[1]
    assert hand(tmp_path, "undo", "messaged", "rep@birch.example")[0] == 0
    assert "1 messages to people who accepted" in listed(tmp_path)


def test_a_message_counts_with_its_note_and_needs_a_new_look_for_answers(tmp_path: Path) -> None:
    ready(tmp_path, with_message("birch"), copy=MESSAGE)
    listed(tmp_path)
    log(tmp_path, "sent", "birch", on=2)
    log(tmp_path, "accepted", "birch")
    hand(tmp_path, "checked")
    before = totals(tmp_path, "opener:linkedin")["A"]
    assert before["contacted"] == 1 and before["connection_requests_accepted"] == 1 and before["replies"] == 0
    conn = db(tmp_path)
    with conn:
        conn.execute("UPDATE integration_events SET at = ?", ((NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),))
    conn.close()
    log(tmp_path, "messaged", "birch")
    assert totals(tmp_path, "opener:linkedin")["A"] == {"contacted": 1, "connection_requests_sent": 1}


@pytest.mark.parametrize("bad, why", [
    ("", "LinkedIn message: its text is empty"), ("Hi {name}", "LinkedIn message: its text is empty or holds {"),
    ("How does Cedar Co plan its routes?", "LinkedIn message: its text names another company"),
    ("Hi Cedarson, thanks.", "LinkedIn message: its text greets another person"),
])  # fmt: skip
def test_a_message_that_is_wrong_is_left_out(tmp_path: Path, bad: str, why: str) -> None:
    ready(tmp_path, with_message("birch", **{"LinkedIn Message": bad}), with_message("cedar"), copy=MESSAGE)
    listed(tmp_path)
    log(tmp_path, "sent", "birch", "cedar", on=2)
    log(tmp_path, "accepted", "birch", "cedar")
    text = listed(tmp_path)
    assert "1 messages to people who accepted" in text and why in text


def test_a_message_column_that_slid_lists_nothing_on_linkedin(tmp_path: Path) -> None:
    names = ("birch", "cedar", "dune", "elm")
    rows = [with_message(n, **{"LinkedIn Message": f"Hi {o.title()}son, thanks."})
            for n, o in zip(names, (*names[1:], names[0]), strict=True)]  # fmt: skip
    ready(tmp_path, *rows, lead("fern"), copy=MESSAGE)
    listed(tmp_path)
    log(tmp_path, "sent", *names, on=2)
    log(tmp_path, "accepted", *names)
    text = listed(tmp_path)
    assert "0 LinkedIn notes to send, 0 messages to people who accepted, 5 calls to make" in text
    assert "linkedin: 4 rows hold another listed person's text or page" in text


def test_call_notes_that_slid_leave_the_messages_listed(tmp_path: Path) -> None:
    names = ("birch", "cedar", "dune")
    rows = [with_message(n, **{"Call Notes": f"Hi {o.title()}son, about the vans."})
            for n, o in zip(names, (*names[1:], names[0]), strict=True)]  # fmt: skip
    ready(tmp_path, *rows, copy=MESSAGE)
    listed(tmp_path)
    log(tmp_path, "sent", *names, on=2)
    log(tmp_path, "accepted", *names)
    text = listed(tmp_path)
    assert "3 messages to people who accepted, 0 calls to make" in text and "phone: 3 rows hold" in text


SECOND = MESSAGE.replace("[phone]", 'second_message = "LinkedIn Message 2"\nproducts = ["Birch Router"]\n[phone]')


def two(name: str, **more: str) -> Row:
    return with_message(name) | {"LinkedIn Message 2": f"One more thing about {name.title()}: who plans Mondays?"} | more


def test_the_second_message_waits_two_days_and_a_reply_ends_it(tmp_path: Path) -> None:
    names = ("birch", "cedar", "dune", "elm")
    ready(tmp_path, *(two(n) for n in names), copy=SECOND)
    listed(tmp_path)
    log(tmp_path, "sent", *names, on=9)
    log(tmp_path, "accepted", *names, on=8)
    assert "4 messages to people who accepted, 0 second messages" in listed(tmp_path)
    assert "record it as messaged first" in log(tmp_path, "messaged-again", "birch")[1]
    log(tmp_path, "messaged", "birch")
    log(tmp_path, "messaged", "cedar", on=2)  # a whole day: it may have gone out at the end of it
    log(tmp_path, "messaged", "dune", "elm", on=3)
    text = listed(tmp_path)
    assert "0 messages to people who accepted, 2 second messages" in text
    assert "One more thing about Dune" in text and "One more thing about Cedar" not in text
    log(tmp_path, "replied", "elm")
    text = listed(tmp_path)
    assert "1 second messages" in text and "1 replied on LinkedIn: answer them yourself" in text
    assert "--- reply to answer 1 of 1: Elm" in text and "One more thing about Elm" not in text
    log(tmp_path, "messaged-again", "dune")
    log(tmp_path, "interested", "elm")
    text = listed(tmp_path)
    assert "0 second messages" in text and "replied on LinkedIn" not in text
    assert "undo messaged-again first" in hand(tmp_path, "undo", "messaged", "rep@dune.example")[1]


def test_two_days_are_forty_eight_hours_from_the_time_it_was_logged() -> None:
    at = "2026-12-20T18:00:00Z"
    row = {"messaged": {"at": at, "logged_at": at}}
    sent = datetime(2026, 12, 20, 18, tzinfo=UTC)
    assert by_hand.quiet(row, sent + timedelta(hours=47, minutes=59))
    assert not by_hand.quiet(row, sent + timedelta(hours=48))


def test_someone_who_replied_and_then_asked_to_stop_is_not_handed_over(tmp_path: Path) -> None:
    ready(tmp_path, two("birch"), copy=SECOND)
    listed(tmp_path)
    log(tmp_path, "sent", "birch", on=2)
    log(tmp_path, "replied", "birch")
    log(tmp_path, "stop", "birch", channel="phone")
    assert "replied on LinkedIn" not in listed(tmp_path)


def test_a_pitch_is_held_at_import_at_planning_and_in_the_list(tmp_path: Path) -> None:
    pitchy = two("birch", **{"LinkedIn Note": "Hi, want a demo of Birch Router?"})
    rows = [pitchy, two("cedar", **{"LinkedIn Message": "Thanks for connecting. Can we book a call?"}), two("dune")]
    text = ready(tmp_path, *rows, copy=SECOND)
    assert text.count("held, since LinkedIn opens with value") == 2 and "birch router" in text
    code, text = bring_in(tmp_path, "leads", *rows, args=("--copy", str(tmp_path / "emails.toml")))
    assert code == 0 and "contact csv:leads-row-2: LinkedIn Note: held" in text
    assert "contact csv:leads-row-3: LinkedIn Message: held" in text and "leads-row-4: LinkedIn" not in text
    plan(tmp_path, *ALLOW)
    text = listed(tmp_path)
    assert "2 LinkedIn notes to send" in text and "want a demo" not in text.split("---", 1)[1]
    log(tmp_path, "sent", "cedar", "dune", on=2)
    log(tmp_path, "accepted", "cedar", "dune")
    text = listed(tmp_path)
    assert "1 messages to people who accepted" in text and "LinkedIn message: held" in text
    rows[0]["LinkedIn Copy Checked"] = "want a demo of birch router?"
    load(tmp_path, sheet(*rows))
    plan(tmp_path, *ALLOW)
    assert "1 LinkedIn notes to send" in listed(tmp_path)


def test_a_file_without_products_is_told_so(tmp_path: Path) -> None:
    assert "has no products list" in ready(tmp_path, lead("birch"))
    said: list[str] = []
    args = ["--crm", "csv", "--files", "x.csv", "--out", str(tmp_path), "--copy", str(tmp_path / "none.toml")]
    assert crm_import.main(args, say=said.append) == 1 and "can't be read" in said[0]
    assert pitch.NO_QUESTION == "no question"


@pytest.mark.parametrize("line", [
    'second_message = "Other"', 'message = "LinkedIn Message"\nsecond_message = " "', 'products = "Birch"',
    'products = [""]', "products = [5]", 'mesage = "LinkedIn Message"',
])  # fmt: skip
def test_a_linkedin_table_with_a_mistake_is_refused(tmp_path: Path, line: str) -> None:
    (tmp_path / "emails.toml").write_text(COPY.replace("[phone]", f"{line}\n[phone]"), encoding="utf-8")
    with pytest.raises(own_copy.BadCopy, match="then maybe message"):
        own_copy.load(tmp_path / "emails.toml")


def test_without_a_message_column_nothing_changes(tmp_path: Path) -> None:
    (tmp_path / "emails.toml").write_text(COPY, encoding="utf-8")
    assert own_copy.load(tmp_path / "emails.toml").message == ""
    ready(tmp_path, lead("birch"))
    listed(tmp_path)
    log(tmp_path, "sent", "birch")
    log(tmp_path, "accepted", "birch")
    assert "0 LinkedIn notes to send, 1 calls to make" in listed(tmp_path)


# --- a later file that leaves people out


def read_from(out: Path) -> list[str]:
    record = csv_send.last(out / "crm" / "csv")
    assert record is not None
    return [Path(f["path"]).name for f in record["files"]]


def first_batch(out: Path, *names: str) -> None:
    """`names` were imported from leads.csv and got their first email."""
    ready(out, *(lead(n) for n in names), copy=COPY.replace("days = 3", "days = 0"))
    listed(out)
    log(out, "sent", *names)
    hand(out, "checked")
    plan(out, *ALLOW)
    assert send(out, answer=f"yes {len(names)}")[0] == 0


def test_a_new_batch_keeps_the_earlier_peoples_follow_ups(tmp_path: Path) -> None:
    first_batch(tmp_path, "birch", "cedar")
    code, text = bring_in(tmp_path, "batch-2", lead("dune"))
    assert code == 0 and "also read again: leads.csv, since 2 people in it are part way through" in text
    assert "(leads-row-2)" in text and "(leads-row-3)" in text
    assert bring_in(tmp_path, "batch-3", lead("elm"))[0] == 0  # and on through the batch after that
    assert read_from(tmp_path) == ["batch-3.csv", "batch-2.csv", "leads.csv"]
    later(tmp_path, 11)
    hand(tmp_path, "checked")
    code, text, fake = send(tmp_path, "--follow-ups", answer="yes 2")
    assert code == 0 and sorted(sent_to(fake)) == ["rep@birch.example", "rep@cedar.example"]
    assert bring_in(tmp_path, "batch-4", lead("fern"))[0] == 0
    assert read_from(tmp_path) == ["batch-4.csv"]  # their emails are finished, so the earlier files are not needed


def test_an_opt_out_or_deal_in_an_earlier_file_still_counts(tmp_path: Path) -> None:
    first_batch(tmp_path, "birch", "cedar")
    load(tmp_path, sheet(lead("birch"), lead("cedar")),
         deals="Deal Name,Stage,Amount,Company,Website\nA,Closed Won,5,Birch Labs,birch.example\n")  # fmt: skip
    code, text = bring_in(tmp_path, "batch-2", lead("dune"))
    assert code == 0 and "leads.csv, deals.csv" in text
    later(tmp_path, 11)
    hand(tmp_path, "checked")
    _code, text, fake = send(tmp_path, "--follow-ups", answer="yes 1")
    assert sent_to(fake) == ["rep@cedar.example"] and "open or won deal" in text


def replaced(out: Path) -> str:
    (out / "leads.csv").unlink()
    return "leads"


def moved(out: Path) -> str:
    (out / "leads.csv").unlink()
    return "batch-2"


def newer(out: Path) -> str:
    return "newer"


@pytest.mark.parametrize("how, why", [
    (replaced, "it was replaced by a file with the same name"), (moved, "leads.csv changed or moved since"),
    (newer, "some people are in both"),
])  # fmt: skip
def test_an_import_that_would_lose_follow_ups_stops_and_says_whose(tmp_path: Path, how: object, why: str) -> None:
    first_batch(tmp_path, "birch", "cedar")
    before = (tmp_path / "crm" / "csv" / "import.json").read_text(encoding="utf-8")
    assert callable(how)
    rows = [lead("dune")] + ([lead("cedar")] if how is newer else [])
    name = how(tmp_path)
    code, text = bring_in(tmp_path, name, *rows)
    assert code == 1 and why in text and "(leads-row-2)" in text and "@" not in text
    assert ("(leads-row-3)" in text) is (how is not newer)
    assert (tmp_path / "crm" / "csv" / "import.json").read_text(encoding="utf-8") == before  # the last one stands
    code, text = bring_in(tmp_path, name, *rows, args=("--end-follow-ups",))
    assert code == 0 and "will not be contacted further" in text
    assert bring_in(tmp_path, name, *rows)[0] == 0  # said once


def test_an_earlier_file_that_cannot_be_read_the_same_way_stops_the_import(tmp_path: Path) -> None:
    first_batch(tmp_path, "birch")
    (tmp_path / "map.toml").write_text('[csv.fields]\nrole = ["Position"]\n', encoding="utf-8")
    row = lead("dune") | {"Position": "CEO"}
    code, text = bring_in(tmp_path, "batch-2", row, args=("--mapping", str(tmp_path / "map.toml")))
    assert code == 1 and "the mapping file is not the one it was imported with" in text
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "leads.csv").write_text(sheet(lead("dune")), encoding="utf-8")
    said: list[str] = []
    args = ["--crm", "csv", "--out", str(tmp_path), "--files", str(tmp_path / "sub" / "leads.csv")]
    assert crm_import.main(args, say=said.append) == 1 and "two files are both named leads.csv" in said[-1]
    (tmp_path / "crm" / "csv" / "import.json").unlink()
    assert "mapping file is not the one" in bring_in(tmp_path, "batch-2", lead("dune"))[1]


def test_many_lost_people_are_counted_not_all_named() -> None:
    text = crm_import.some({str(n): f"Company {n} (leads-row-{n})" for n in range(12)})
    assert text.endswith("Company 9 (leads-row-9) and 2 more")


def test_who_is_part_way_through(tmp_path: Path) -> None:
    names = ("noted", "called", "accepted", "messaged", "answered", "stopped", "old", "nobody", "emailed")
    ready(tmp_path, *(with_message(n) for n in names), copy=MESSAGE)
    listed(tmp_path)

    def left() -> set[str]:
        conn = db(tmp_path)
        found = unfinished.people(conn, datetime.now(UTC))
        conn.close()
        return {n for n in names if email_hash(f"rep@{n}.example") in found}

    assert left() == set()
    log(tmp_path, "sent", "noted", "accepted", "messaged", "answered", "stopped", "emailed", on=4)
    log(tmp_path, "sent", "old", on=31)
    log(tmp_path, "no-answer", "called", channel="phone")
    log(tmp_path, "accepted", "accepted", "messaged")
    log(tmp_path, "messaged", "messaged")
    log(tmp_path, "messaged-again", "messaged")
    log(tmp_path, "interested", "answered")
    log(tmp_path, "stop", "stopped")
    assert left() == {"noted", "called", "accepted", "messaged", "emailed"}  # none of them has an email yet
    hand(tmp_path, "checked")
    plan(tmp_path, *ALLOW)
    conn = db(tmp_path)
    wanted = {r[0] for r in conn.execute("SELECT DISTINCT to_sha256 FROM outreach_log")}
    conn.close()
    assert email_hash("rep@nobody.example") in wanted  # shown only
    code, text, _fake = send(tmp_path, answer="yes 5")
    assert code == 0, text
    assert left() >= {"noted", "accepted", "messaged", "emailed"}
    later(tmp_path, 31)  # the emails are over: only an accepted request still waits for its message
    assert left() == {"called", "accepted"}


def test_no_outreach_yet_means_nobody_is_lost(tmp_path: Path) -> None:
    conn = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn)
    assert unfinished.people(conn, datetime.now(UTC)) == set()
    conn.close()
    (tmp_path / "a.csv").write_text(sheet(lead("birch")), encoding="utf-8")
    assert csv_send.people(tmp_path / "a.csv", fieldmap.load(None, "csv")) == {email_hash("rep@birch.example")}


def test_the_log_from_before_keeps_its_rows(tmp_path: Path) -> None:
    """Migration 014 rebuilds outreach_log: what was recorded under 013 is all there, and `messaged` is now taken."""
    folder = tmp_path / "old"
    folder.mkdir()
    for path in sorted(warehouse.MIGRATIONS.glob("0*.sql"))[:13]:
        (folder / path.name).write_bytes(path.read_bytes())
    conn = warehouse.connect(tmp_path / "w.db")
    warehouse.migrate(conn, folder)
    row = ("acme", "a" * 64, "phone", "no_answer", "2026-12-20", "t1", "t2", "opener", "A")
    sql = ("INSERT INTO outreach_log (tenant, to_sha256, channel, event, day, at, logged_at, test, version) VALUES "
           "(?, ?, ?, ?, ?, ?, ?, ?, ?)")  # fmt: skip
    with conn:
        conn.execute(sql, row)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, (*row[:3], "messaged_again", *row[4:]))
    assert warehouse.migrate(conn) == ["014_person_ids.sql", "016_missed_revenue.sql"]
    assert [tuple(r) for r in conn.execute("SELECT * FROM outreach_log")] == [row]
    with conn:
        conn.execute(sql, (*row[:3], "messaged_again", *row[4:]))
    conn.close()


def test_the_options_go_with_csv_only(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        crm_import.main(["--crm", "hubspot", "--end-follow-ups"])
    assert "go with --crm csv" in capsys.readouterr().err
