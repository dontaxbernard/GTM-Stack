"""The regular check (`cli/regular_check.py`): made when it is due, however long the computer slept, and never more than
a look. Each test's CRM keeps what it was sent, so "nothing was changed" is read off the wire."""

from __future__ import annotations

import base64
import email
import json
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack.cli import crm_watch, run_health
from gtm_stack.cli import regular_check as rc
from gtm_stack.cli import regular_state as rs
from gtm_stack.cli.page_work import Last, Work
from gtm_stack.core.client import Monitor, Request, Response
from gtm_stack.crm import key_check, sync
from gtm_stack.crm_writeback import worklist
from gtm_stack.data import briefs, warehouse
from tests.cli.test_page_clean import Business
from tests.crm.test_crm_connectors import SF, TOKEN, hs_page, reply
from tests.crm.test_key_check import READS, objects, scopes
from tests.email_sending import test_mail as tm

ANA, RAY = "ana@acme.example", "ray@acme.example"
MONTHLY = {"every": "month", "day": 1, "hour": 9}


def nap(_: float) -> None:
    time.sleep(0.001)


def company(i: int | str, name: str = "", site: str = "") -> dict[str, Any]:
    return {"id": str(i), "properties": {
        "name": name or f"Firm {i}", "domain": site or f"firm{i}.example", "industry": "x", "country": "US",
        "numberofemployees": "5", "hubspot_owner_id": "7"}}  # fmt: skip


class World:
    """HubSpot and a mailbox on one wire. `down`: HubSpot is not answering."""

    def __init__(self) -> None:
        self.companies = [company(i) for i in range(1, 9)]
        self.scopes, self.down, self.mail = list(READS), False, tm.Fake()
        self.sent: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        path = urlsplit(request.url).path
        if "hubapi" not in request.url:
            return self.mail.send(request, timeout)
        self.sent.append(request)
        if self.down:
            return reply(503, {})
        if path == key_check.KEY_SCOPES:
            return scopes(*self.scopes)
        return hs_page(self.companies if path.endswith("/companies") else [])

    def emails(self) -> list[Any]:
        out = []
        for r in self.mail.writes():
            m = email.message_from_bytes(base64.urlsafe_b64decode(json.loads(r.body or b"")["raw"]))
            out.append((m["To"], m["Subject"], m.as_string().replace("=\n", "")))
        return out


class Office:
    """One business's computer. `later` moves its past back, so a month goes by in no time."""

    def __init__(self, tmp: Path, crm: str = "hubspot") -> None:
        self.out, self.crm, self.world, self.lines = tmp / "out", crm, World(), list[str]()
        self.env = tm.ENV | {"HUBSPOT_TOKEN": TOKEN}
        self.w = Work("acme", self.out, self.out / "warehouse.db", self.env, transport=self.world, sleep=nap)
        self.home = rs.home(self.out, "acme", crm)

    def mail_on(self, **settings: str) -> None:
        conn = rc._db(self.w)
        tm.on(conn, "gmail", **{**tm.LIVE, **settings})
        conn.close()

    def set_up(self, *emails: str, **when: Any) -> None:
        rc.set_up(self.w, self.crm, datetime.now(UTC), **{**MONTHLY, **when}, emails=emails)

    def go(self, *args: str, now: datetime | None = None, answer: str = "yes") -> int:
        self.lines.clear()
        return rc.main(["--tenant", "acme", "--crm", self.crm, "--out", str(self.out), "--db", str(self.w.db), *args],
                       env=self.env, transport=self.world, say=self.lines.append, ask=lambda q: answer,
                       clock=lambda: now or datetime.now(UTC), sleep=nap)  # fmt: skip

    def later(self, **ago: float) -> None:
        for name in (rs.SCHEDULE, rs.STATE):
            path = self.home / name
            text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", lambda m: (
                datetime.strptime(m[0], rc.STAMP) - timedelta(**ago)).strftime(rc.STAMP), path.read_text())  # fmt: skip
            path.write_text(text)

    @property
    def st(self) -> dict[str, Any]:
        return rs.state(self.home)

    @property
    def said(self) -> str:
        return " ".join(self.lines)

    def shown(self) -> str:
        return " ".join(rc.status(self.w, self.crm, datetime.now(UTC)))


@pytest.fixture
def o(tmp_path: Path) -> Office:
    return Office(tmp_path)


# --- when -----------------------------------------------------------------------------------------------------------

S = {"every": "month", "day": 1, "hour": 9, "set_at": "2026-12-01T00:00:00Z"}


def local(*parts: int) -> datetime:
    return datetime(*parts).astimezone()  # type: ignore[arg-type]


@pytest.mark.parametrize(("s", "now", "last", "following"), [
    (S, (2027, 1, 1, 8, 59), (2026, 12, 1, 9), (2027, 1, 1, 9)), (S, (2027, 1, 1, 9), (2027, 1, 1, 9), (2027, 2, 1, 9)),
    (S | {"day": 28}, (2027, 2, 28, 10), (2027, 2, 28, 9), (2027, 3, 28, 9)),
    (S | {"day": 28}, (2027, 3, 1, 0), (2027, 2, 28, 9), (2027, 3, 28, 9)),
    (S | {"every": "week", "day": 0}, (2027, 1, 4, 8), (2026, 12, 28, 9), (2027, 1, 4, 9)),
    (S | {"every": "week", "day": 0}, (2027, 1, 5, 8), (2027, 1, 4, 9), (2027, 1, 11, 9)),
    (S | {"every": "week", "day": 6}, (2027, 1, 4, 8), (2027, 1, 3, 9), (2027, 1, 10, 9)),
    # The clocks change on March 14 and November 1, 2026: still 9 o'clock on the wall.
    (S | {"every": "week", "day": 0}, (2026, 3, 16, 9), (2026, 3, 16, 9), (2026, 3, 23, 9)),
    (S, (2026, 11, 1, 9), (2026, 11, 1, 9), (2026, 12, 1, 9))])  # fmt: skip
def test_the_last_and_next_time_are_by_the_clock_on_the_wall(los_angeles: None, s: dict[str, Any], now: tuple[int, ...],
                                                            last: tuple[int, ...], following: tuple[int, ...]) -> None:
    assert rc.slots(s, local(*now)) == (local(*last), local(*following))


def test_a_computer_asleep_for_months_owes_one_check_not_one_a_month(los_angeles: None) -> None:
    st = {"done_at": "2026-12-01T18:00:00Z"}
    assert rc.due(S, st, local(2027, 1, 1, 8)) is None
    assert rc.due(S, st, local(2027, 5, 20, 12)) == local(2027, 5, 1, 9)
    assert rc.due(S, {"done_at": "2027-05-20T20:00:00Z"}, local(2027, 5, 21, 12)) is None


def test_a_first_check_is_due_at_once_and_a_new_schedule_does_not_repeat_the_last(los_angeles: None) -> None:
    now = local(2027, 1, 20, 12)
    assert rc.due(S, {}, now) == datetime(2026, 12, 1, tzinfo=UTC)
    assert rc.due(S | {"set_at": "junk"}, {}, now) == now
    done = {"done_at": "2026-12-28T18:00:00Z"}
    assert rc.due(S | {"set_at": "2027-01-19T00:00:00Z"}, done, now) is None
    assert rc.due(S | {"set_at": "2027-01-19T00:00:00Z"}, done | {"due_at": "2027-01-01T17:00:00Z"}, now) == local(
        2027, 1, 1, 9)  # it failed before the change, so it is still owed


@pytest.mark.parametrize("bad", ["2031-01-01T00:00:00Z", "yesterday", 7, None])
def test_a_clock_that_ran_ahead_or_a_damaged_time_never_puts_checks_off(bad: object) -> None:
    now = datetime(2027, 1, 20, 12, tzinfo=UTC)
    assert rc.due(S, {"done_at": bad}, now) == datetime(2026, 12, 1, tzinfo=UTC)


def test_three_tries_an_hour_apart_then_one_a_day() -> None:
    now = datetime(2027, 1, 20, 12, tzinfo=UTC)
    tried = {"tried_at": "2027-01-20T11:00:00Z"}
    assert rc.now_due(S, tried | {"tries": 2}, now)
    assert not rc.now_due(S, tried | {"tries": 3}, now)
    assert rc.now_due(S, tried | {"tries": 3}, now + timedelta(hours=22))
    assert rc.now_due(S, {"done_at": "2027-01-20T11:00:00Z", "mail": {"to": []}}, now)


# --- the whole path ---------------------------------------------------------------------------------------------------


def test_from_set_up_to_the_second_months_summary_and_the_crm_is_only_read(o: Office) -> None:
    o.mail_on()
    o.world.companies.append(company(9, "FIRM 1", "https://www.firm1.example"))
    assert o.go("--every", "month", "--email", ANA, "--email", RAY.upper()) == 0 and "timer on" in o.said
    assert o.go("--needs") == 0
    assert [x.split("\t")[0] for x in o.lines] == ["HUBSPOT_TOKEN", "GTM_ACME_ID", "GTM_ACME_SECRET", "GTM_ACME_REFRESH"]
    assert o.go("--check-key") == 0 and o.go("--due") == 0
    assert o.go("--run") == 0, o.said
    assert [to for to, *_ in o.world.emails()] == [ANA, RAY]
    _, subject, body = o.world.emails()[0]
    assert re.fullmatch(r"GTM Stack checked HubSpot: \d+ problems? found", subject)
    assert "first check of HubSpot" in body and "1 possible merge " in body and "until your manager approves it" in body
    assert "Firm" not in body + o.said and "To stop it, open GTM Stack" in body
    (pair,) = worklist.proposals(o.w.folder("hubspot"))
    assert (pair.kind, pair.decision) == ("merge", "")
    assert o.go("--due") == rc.NOT_DUE and o.go("--run") == rc.NOT_DUE and len(o.world.emails()) == 2
    o.later(days=40)
    o.world.companies.append(company(10, "Firm 2", "firm2.example"))
    assert o.go("--due") == 0 and o.go("--run") == 0, o.said
    assert "New since the last check: 1 possible duplicate and 0 missing or odd details." in o.world.emails()[2][2]
    assert "1 new problem" in o.world.emails()[2][1] and "It was late because" in o.world.emails()[2][2]
    assert "New since the last check: 1 possible duplicate" in o.shown() and "2 possible merges" in o.shown()
    assert {(r.method, urlsplit(r.url).path) for r in o.world.sent if r.method != "GET"} == {
        ("POST", key_check.KEY_SCOPES)}  # fmt: skip
    kept = "".join(p.read_text(errors="replace") for p in o.out.rglob("*") if p.is_file())
    assert TOKEN not in kept + o.said and "rtok" not in kept
    assert (o.home.stat().st_mode & 0o777) == 0o700
    found = json.loads((o.out / "health" / "regular-check-hubspot-latest.json").read_text())
    assert found["ok"] is True


def test_without_emails_nothing_is_sent_and_nothing_is_asked(o: Office) -> None:
    assert o.go("--every", "week", "--day", "Friday", answer="no") == 0
    assert rs.schedule(o.home) and o.go("--run") == 0
    assert "mail" not in o.st and o.world.mail.sent == []
    assert o.go("--status") == 0 and "Every Friday at 9 AM" in o.said


@pytest.mark.parametrize("changed", ["crm.objects.contacts.write", "crm.objects.companies.write"])
def test_a_key_that_can_write_is_caught_before_anything_is_read_and_someone_is_told_once(o: Office,
                                                                                        changed: str) -> None:
    o.mail_on()
    o.set_up(ANA)
    o.world.scopes.append(changed)
    assert o.go("--check-key") == rc.KEY_WRITES and changed in o.said and TOKEN not in o.said
    assert o.go("--due") == 0 and o.go("--run") == rc.KEY_WRITES
    assert {urlsplit(r.url).path for r in o.world.sent} == {key_check.KEY_SCOPES}
    ((_, subject, body),) = o.world.emails()
    assert subject == "GTM Stack could not check HubSpot" and "Nothing was changed." in body and changed not in body
    assert "can do more than read" in o.shown() and "It was deleted from this computer" in o.shown()
    assert "seen_at" not in o.st  # the script takes the timer away
    assert o.go("--run") == rc.KEY_WRITES and len(o.world.emails()) == 1
    detail = json.loads((o.out / "health" / "regular-check-hubspot-latest.json").read_text())
    assert (detail["ok"], detail["detail"]) == (False, "check refused: key_writes")
    o.world.scopes.remove(changed)
    assert o.go("--check-key") == 0 and o.st["tries"] == 0 and o.go("--due") == 0 and o.go("--run") == 0
    assert not {"why", "tries", "told", "due_at", "tried_at"} & set(o.st) and "can do more" not in o.shown()


def test_a_crm_that_is_down_is_tried_three_times_then_daily_and_told_once(o: Office) -> None:
    o.mail_on()
    o.set_up(ANA)
    o.world.down = True
    for n in (1, 2, 3):
        assert o.go("--due") == 0 and o.go("--run") == rc.FAILED and o.st["tries"] == n
        assert len(o.world.emails()) == (n == 3)
        o.later(hours=1)
    assert o.go("--due") == rc.NOT_DUE
    o.later(hours=23)
    assert o.go("--due") == 0 and o.go("--run") == rc.FAILED and len(o.world.emails()) == 1
    assert "HTTP 503" in o.shown() and "has not been made" in o.shown()
    o.world.down = False
    assert o.go("--now") == 0 and len(o.world.emails()) == 2


def test_a_missing_saved_key_says_what_to_do(o: Office) -> None:
    o.set_up()
    o.env["HUBSPOT_TOKEN"] = o.w.env["HUBSPOT_TOKEN"] = ""
    assert o.go("--run") == rc.FAILED and "the saved key is missing (HUBSPOT_TOKEN). Press Save" in o.said
    assert o.world.sent == []


def test_saving_again_after_a_failure_tries_at_the_next_hour_and_keeps_the_check_owed(o: Office) -> None:
    o.set_up()
    assert o.go("--run") == 0
    o.later(days=40)
    o.world.down = True
    for _ in range(3):
        assert o.go("--run") == rc.FAILED
    assert o.go("--due") == rc.NOT_DUE
    o.set_up(day=15)
    assert o.go("--due") == 0 and "has not been made" in o.shown()


def test_so_much_changed_that_a_person_has_to_look(o: Office) -> None:
    o.mail_on()
    o.set_up(ANA)
    assert o.go("--run") == 0
    o.later(days=40)
    for c in o.world.companies:
        c["properties"]["hubspot_owner_id"] = None
    assert o.go("--run") == 0 and "So much changed at once" in o.said and "New since" not in o.said
    assert "a person should look" in o.world.emails()[1][1] and "So much changed at once" in o.shown()
    assert o.go("--start-over") == 0 and "found" not in o.st and "So much" not in o.shown()
    assert o.go("--now") == 0 and "New since the last check: 0 possible duplicates" in o.said


def test_a_check_made_by_hand_before_counts_from_there_and_a_damaged_one_asks_a_person(o: Office) -> None:
    o.set_up()
    assert o.go("--run") == 0
    (o.home / rs.STATE).unlink()
    assert o.go("--run") == 0 and "New since the last check" in o.said
    (o.home / rs.STATE).unlink()
    (o.out / "crm" / "hubspot" / "last_check.json").write_text("{")
    assert o.go("--run") == 0 and "The record of the last check is damaged" in o.said


def test_a_check_that_cannot_compare_is_tried_again(o: Office) -> None:
    o.set_up()
    o.world.companies = [company(1)]
    assert o.go("--now", now=datetime.now(UTC) + timedelta(days=3)) == rc.FAILED  # the copy looks three days old
    assert "what is new could not be worked out" in o.said


# --- files instead of a CRM -------------------------------------------------------------------------------------------


def export(o: Office, rows: int, name: str = "companies.csv") -> None:
    lines = [f"Firm{n},firm{n}.example,x,US,5,Bo" for n in range(rows)]
    (rc.files(o.w) / name).write_text("Company Name,Website,Industry,Country,Employees,Owner\n" + "\n".join(lines) + "\n")


def test_files_are_read_from_one_folder_and_old_ones_are_noticed(tmp_path: Path) -> None:
    o = Office(tmp_path, "csv")
    assert o.go("--every", "month") == 0 and o.go("--needs") == 0 and o.lines == [] and o.go("--check-key") == 0
    assert o.go("--run") == rc.FAILED and "there is no CSV file in" in o.said
    export(o, 6, "Companies.CSV")
    assert o.go("--run") == 0, o.said
    assert "Your files stay as they are" in o.said and o.world.sent == []
    o.later(days=40)
    assert o.go("--run") == 0 and "The files are the same as last time" in o.said
    o.later(days=40)
    export(o, 7, "Companies.CSV")
    assert o.go("--run") == 0 and "same as last time" not in o.said


def test_a_file_that_cannot_be_read_fails_with_why(tmp_path: Path) -> None:
    o = Office(tmp_path, "csv")
    o.set_up()
    (rc.files(o.w) / "x.csv").write_text("nothing,known\n1,2\n")
    assert o.go("--run") == rc.FAILED and "Your customers were not read" in o.said


# --- someone is in the middle of a cleanup --------------------------------------------------------------------------


def raises(o: Office, *, now: datetime | None = None, since: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    try:
        rc.busy(o.w, "hubspot", since or now, now)
    except (rc.Waits, rs.Failed) as err:
        return f"{type(err).__name__}: {err}"
    return ""


def test_a_check_waits_while_someone_answers_but_not_for_ever(o: Office) -> None:
    o.set_up()
    assert o.go("--run") == 0 and raises(o) == ""
    made = o.w.folder("hubspot") / worklist.MADE
    os.utime(made, (made.stat().st_mtime - 600,) * 2)
    assert raises(o) == "Waits: someone is answering the last list"
    now = datetime.now(UTC)
    assert raises(o, now=now + timedelta(hours=2)) == "" == raises(o, since=now - timedelta(days=8))
    o.later(days=40)
    before = made.read_bytes()
    assert o.go("--run") == rc.DONE and "waiting: someone is answering" in o.said and made.read_bytes() == before
    assert "The next check is waiting: someone is answering the last list." in o.shown() and "tries" not in o.st
    o.later(days=8)  # eight days of waiting is long enough
    os.utime(made.parent / worklist.MERGES)
    assert o.go("--run") == rc.DONE and "waiting" not in o.said + " ".join(o.st) + o.shown()


def test_a_check_waits_for_the_manager_a_running_cleanup_and_the_rest_of_one(
        o: Office, monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    lock = o.out / "writeback" / "acme" / "hubspot" / "writeback.lock"
    lock.parent.mkdir(parents=True)
    now = datetime.now(UTC)
    with sync.lock(lock), pytest.raises(rc.Waits, match="a cleanup is running now"):
        rc.busy(o.w, "hubspot", now, now)
    assert raises(o) == ""
    monkeypatch.setattr(o.w, "last", lambda crm: Last("r1", {}, {}, rest=4))
    assert "isn't finished" in raises(o)
    monkeypatch.setattr(o.w, "last", lambda crm: Last("r1", {}, {}, open=True))
    assert raises(o).startswith("Failed: a cleanup stopped part-way")


def test_a_list_the_manager_was_asked_about_is_left_alone_for_a_week(tmp_path: Path) -> None:
    biz = Business(tmp_path)
    biz.ready("yes")
    o = Office(tmp_path)
    o.w = biz.work
    o.w.env["HUBSPOT_TOKEN"] = "x"
    now = datetime.now(UTC)
    o.w.ready = None
    assert raises(o, now=now) == "Waits: your manager has been asked about the last list"
    assert raises(o, now=now + timedelta(days=8), since=now + timedelta(days=8)) == ""


def test_the_page_knows_a_check_is_at_work(o: Office) -> None:
    assert not rs.running(o.out, "acme")
    o.set_up()
    with sync.lock(o.home / rs.LOCK):
        assert rs.running(o.out, "acme") and not rs.running(o.out, "other")
        assert o.go("--run") == rc.NOT_DUE and "another run" in o.said
    assert not rs.running(o.out, "acme")


# --- the summary email ------------------------------------------------------------------------------------------------


def test_an_email_the_provider_turned_down_is_sent_later_and_the_check_is_not_repeated(o: Office) -> None:
    o.mail_on()
    o.set_up(ANA)
    send = "/gmail/v1/users/me/messages/send"
    o.world.mail.routes[send] = (400, {})
    assert o.go("--run") == 0 and "1 of 1 could not be sent" in o.said and "mail" in o.st
    reads = len(o.world.sent)
    o.world.mail.routes[send] = (200, {"id": "g-1"})
    assert o.go("--due") == 0 and o.go("--run") == 0 and len(o.world.sent) == reads
    assert len(o.world.emails()) == 2 and "mail" not in o.st and "not emailed" not in o.shown()
    assert o.go("--run") == rc.NOT_DUE


def test_an_email_that_may_have_arrived_is_not_sent_again(o: Office) -> None:
    o.mail_on()
    o.set_up(ANA)
    o.world.mail.routes["/gmail/v1/users/me/messages/send"] = (500, {})
    assert o.go("--run") == 0 and "1 of 1 may not have arrived" in o.said
    assert "mail" not in o.st and o.go("--run") == rc.NOT_DUE


def test_an_email_is_given_up_after_a_day_and_the_page_says_so(o: Office) -> None:
    o.mail_on()
    o.set_up(ANA)
    o.env["GTM_SENDING_MODE"] = "off"
    assert o.go("--run") == 0 and "mail" in o.st and o.world.emails() == []
    o.later(hours=25)
    assert o.go("--run") == 0 and "mail" not in o.st and o.go("--due") == rc.NOT_DUE
    assert "The last summary was not emailed" in o.shown()


def test_someone_taken_off_the_list_does_not_get_the_email_that_was_waiting(o: Office) -> None:
    o.mail_on()
    o.set_up(ANA)
    o.env["GTM_SENDING_MODE"] = "off"
    assert o.go("--run") == 0
    o.env["GTM_SENDING_MODE"] = "live"
    o.set_up()
    assert o.go("--run") == 0 and o.world.emails() == [] and "mail" not in o.st


def test_a_mailbox_turned_off_since_does_not_stop_the_check(o: Office) -> None:
    o.mail_on()
    o.set_up(ANA)
    conn = rc._db(o.w)
    ig.disable(conn, "acme", "gmail")
    conn.close()
    assert o.go("--needs") == 0 and o.lines == ["HUBSPOT_TOKEN\tHubSpot key (read only)"]
    assert o.go("--run") == 0 and "no email account is connected" in o.said and "done_at" in o.st


@pytest.mark.parametrize(("to", "why"), [("ana@rival.example", "not at your own company"), ("ana", "not an email")])
def test_the_summary_is_never_set_up_for_a_stranger(o: Office, to: str, why: str) -> None:
    o.mail_on()
    assert o.go("--every", "month", "--email", to) == rc.FAILED and why in o.said and rs.schedule(o.home) is None


def test_the_summary_needs_a_typed_yes(o: Office) -> None:
    o.mail_on()
    assert o.go("--every", "month", "--email", ANA, answer="y") == rc.FAILED and "nothing was saved" in o.said
    assert rs.schedule(o.home) is None


# --- damage, crashes and mistakes ---------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["", "{", "[]", "{}", json.dumps(MONTHLY),
                                  json.dumps({**S, "emails": "ana", "from": ""}),
                                  json.dumps({**S, "emails": [], "from": "", "day": 31}),
                                  json.dumps({**S, "emails": [], "from": "", "hour": "9"}),
                                  json.dumps({**S, "emails": [], "from": "", "day": True}),
                                  json.dumps({**S, "emails": [], "from": "", "every": "year"})])  # fmt: skip
def test_a_damaged_schedule_is_said_plainly_and_setting_it_up_again_fixes_it(o: Office, text: str) -> None:
    o.set_up()
    (o.home / rs.SCHEDULE).write_text(text)
    for do in ("--due", "--run", "--needs", "--status"):
        assert o.go(do) == rc.FAILED and "Set the check up again" in o.said
    o.set_up()
    assert o.go("--run") == 0


def test_a_damaged_state_makes_a_check_early_never_skips_one(o: Office) -> None:
    o.set_up()
    assert o.go("--run") == 0
    (o.home / rs.STATE).write_text("{")
    assert o.go("--due") == 0 and o.go("--run") == 0


@pytest.mark.parametrize("bad", [{"day": 29}, {"day": 0}, {"hour": 24}, {"every": "week", "day": 7}, {"every": "day"}])
def test_a_time_that_does_not_come_every_month_is_refused(o: Office, bad: dict[str, Any]) -> None:
    with pytest.raises(rs.Failed, match="from 1 to 28"):
        o.set_up(**bad)
    assert not o.home.exists()


def boom(err: Exception) -> Callable[..., Any]:
    def go(*a: Any, **k: Any) -> Any:
        raise err

    return go


@pytest.mark.parametrize(("err", "said"), [
    (OSError(28, "No space left on device"), "a file could not be read or saved (OSError)"),
    (ValueError("Firm 1"), "(ValueError)"), (warehouse.MigrationError("x"), "another version of GTM Stack"),
    (sync.Busy("another run is using this warehouse"), "another run is using")])  # fmt: skip
def test_what_breaks_half_way_is_said_without_a_customers_name(o: Office, monkeypatch: pytest.MonkeyPatch,
                                                               err: Exception, said: str) -> None:  # fmt: skip
    o.set_up()
    monkeypatch.setattr(crm_watch, "main", boom(err))
    assert o.go("--run") == rc.FAILED and said in o.said and "Firm" not in o.said and said.split("(")[0] in o.shown()
    monkeypatch.undo()
    assert o.go("--run") == 0


def test_a_warehouse_from_another_version_is_refused_and_closed(o: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warehouse, "migrate", boom(warehouse.MigrationError("newer")))
    assert o.go("--every", "month", "--email", ANA) == rc.FAILED and "newer" in o.said


def test_details_that_could_not_be_looked_up_are_named(o: Office, monkeypatch: pytest.MonkeyPatch) -> None:
    o.set_up()
    monkeypatch.setattr(o.w.__class__, "_lists", lambda w, crm: _short(w, crm))
    assert o.go("--run") == 0 and "that list is not complete" in o.said


def _short(w: Work, crm: str) -> str:
    worklist.save(w.folder(crm), [], [])
    return "Missing details could not be looked up: no luck."


def test_a_silent_stop_is_said(o: Office) -> None:
    now = datetime.now(UTC)
    assert o.shown() == "No regular check is set up."
    o.set_up()
    assert "The timer is not on yet" in o.shown()
    assert o.go("--due") == 0 and "not on yet" not in o.shown()
    briefs.write(o.home / rs.STATE, {"seen_at": (now - timedelta(hours=3)).strftime(rc.STAMP)})
    assert "it has stopped. Press Save" in o.shown()
    briefs.write(o.home / rs.STATE, {"seen_at": now.strftime(rc.STAMP)})
    o.later(days=3)
    briefs.write(o.home / rs.STATE, {"seen_at": now.strftime(rc.STAMP)})
    assert "started and never finished" in o.shown()


def test_off_forgets_the_schedule_and_the_waiting_email_and_keeps_what_was_found(o: Office) -> None:
    assert o.go("--off") == 0 and not o.home.exists()
    o.set_up()
    assert o.go("--due") == 0 and o.go("--run") == 0 and o.go("--off") == 0
    for do in ("--due", "--run", "--needs"):
        assert o.go(do) == rc.NO_SCHEDULE
    assert "found" in o.st and "seen_at" not in o.st and o.go("--off") == 0


def test_starting_over_with_nothing_read_yet_says_so(o: Office) -> None:
    assert o.go("--start-over") == 1 and "no copy of the CRM" in o.said


def test_a_bad_business_name_or_day_is_refused(o: Office, capsys: pytest.CaptureFixture[str]) -> None:
    assert rc.main(["--tenant", "../x", "--crm", "csv", "--status"], say=o.lines.append) == 1 and "bad tenant" in o.said
    for day in ("someday", "-1", "²"):
        with pytest.raises(SystemExit):
            o.go("--every", "month", f"--day={day}")
        assert "a day of the week, or a day of the month" in capsys.readouterr().err


def test_a_mapping_file_is_passed_on_to_the_timer(o: Office, tmp_path: Path) -> None:
    assert o.go("--every", "month", "--day", "15", "--mapping", str(tmp_path / "m.toml")) == 0 and o.said.endswith("/m.toml")
    assert (rs.schedule(o.home) or {})["day"] == 15


# --- Salesforce -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("writes", [False, True])
def test_a_salesforce_user_is_asked_about_before_every_check(tmp_path: Path, writes: bool) -> None:
    o = Office(tmp_path, "salesforce")
    o.env |= {"SALESFORCE_INSTANCE_URL": SF, "SALESFORCE_CLIENT_ID": "cid", "SALESFORCE_CLIENT_SECRET": "made-up"}
    seen: list[str] = []

    class Org:
        def send(self, request: Request, timeout: float) -> Response:
            path = urlsplit(request.url).path
            seen.append(path)
            if path.endswith("/token"):
                return reply(200, {"access_token": "at-1", "instance_url": SF})
            if path == key_check.OBJECTS:
                return objects(Lead={"createable": writes})
            return reply(200, {"records": [], "done": True, "totalSize": 0})

    o.world = Org()  # type: ignore[assignment]
    o.set_up()
    assert o.go("--needs") == 0 and len(o.lines) == 3
    code = o.go("--run")
    if writes:
        assert code == rc.KEY_WRITES and "can add leads" in o.said and not any(p.endswith("/query") for p in seen)
    else:
        assert any(p.endswith("/query") for p in seen), o.said


def test_its_health_details_are_the_fixed_kind(o: Office) -> None:
    for detail in ("key_writes", "not_made"):
        run_health.record(o.out, "regular-check-hubspot", ok=False, monitor=Monitor(),
                          detail=f"check refused: {detail}")  # fmt: skip
