"""The page's regular check screen, pressed the way a person does (`cli/page_regular.py`)."""

from __future__ import annotations

import os
import shlex
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from gtm_stack.cli import page
from gtm_stack.cli import regular_check as rc
from gtm_stack.cli import regular_state as rs
from gtm_stack.cli.page_work import NAMES
from gtm_stack.crm import sync
from tests.cli.page_browser import Person, Seen
from tests.cli.test_regular_check import ANA, Office, nap


class Desk(Office):
    """The same made-up business, with the page open on it and a Desktop to leave files on."""

    def __init__(self, tmp: Path, crm: str = "hubspot") -> None:
        super().__init__(tmp, crm)
        self.w.env = {}
        self.out.mkdir()
        self.p = Person(page.App(self.w))

    def see(self) -> Seen:
        return self.p.see(f"/regular?crm={self.crm}")

    def save(self, **typed: str) -> page.Reply:
        form = self.see().form("/regular/save")
        typed = {"when": "month-1", "hour": "9"} | ({"yes": ""} if "yes" in form["fields"] else {}) | typed
        return self.p.press(form, **typed)

    def press(self, action: str) -> Seen:
        assert self.p.press(self.see().form(action)).status == 303
        self.finish()
        return self.see()

    def finish(self) -> None:
        while self.w.running():
            nap(0)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "Ana's Mac" / "Desktop").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path / "Ana's Mac"))
    return tmp_path / "Ana's Mac"


@pytest.fixture
def d(tmp_path: Path, home: Path) -> Desk:
    return Desk(tmp_path)


def refused(r: page.Reply, status: int, says: str) -> bool:
    return r.status == status and says in Seen(r.body.decode()).text


def program(d: Desk, home: Path, way: str = "on") -> Path:
    return home / "Desktop" / f"Turn {way} the regular check ({NAMES[d.crm]}).command"


def test_set_up_with_a_summary_and_one_file_is_left_to_double_click(d: Desk, home: Path) -> None:
    d.mail_on()
    before = d.see()
    assert "It never changes your CRM" in before.text and "Don't use the key you clean with" in before.text
    assert "from sdr@acme.example" in before.text and "That key can send email" in before.text
    assert "Anyone who uses this computer account could use it to read" in before.text
    assert "A computer that is off can't email anyone" in before.text and "How it is going" not in before.text
    assert d.save(when="week-4", hour="17", emails=f"{ANA}; ray@acme.example,", yes="yes").status == 303
    s = rs.schedule(d.home)
    assert s and (s["every"], s["day"], s["hour"], s["emails"], s["from"]) == (
        "week", 4, 17, [ANA, "ray@acme.example"], "sdr@acme.example")  # fmt: skip
    seen = d.see()
    path = program(d, home)
    assert f"One step is left: double-click “{path.stem}”" in seen.text and "The timer is not on yet" in seen.text
    assert "Every Friday at 5 PM" in seen.text and f"{ANA}, ray@acme.example" in seen.form("/regular/save")["fields"]["emails"]
    assert path.stat().st_mode & 0o100
    (line,) = [x for x in path.read_text().splitlines() if "regular_check.sh" in x]
    args = shlex.split(line)
    at = args.index(str(rc.SCRIPT))
    assert args[at + 1:at + 6] == ["on", "acme", "hubspot", str(d.out), str(d.w.db)] and os.access(rc.SCRIPT, os.X_OK)
    assert d.go("--due") == 0  # the program turned it on
    d.save(when="month-15", emails=ANA, yes="yes")
    seen = d.see()
    assert "The timer is already on" in seen.text and "One step is left" not in seen.text
    assert "month, on day 15," in seen.text and path.is_file()


def test_the_first_page_leads_there_and_says_when_checks_have_stopped(d: Desk) -> None:
    assert not any(x.startswith("/regular") for x in d.p.see().links)  # nothing was read yet
    d.set_up()
    assert d.go("--run") == 0
    seen = d.p.see()
    assert "/regular?crm=hubspot" in seen.links and "The timer is not on yet" in seen.text
    (d.home / rs.SCHEDULE).write_text("{")
    assert "schedule.json of the regular check is damaged" in d.p.see().text


def test_a_damaged_schedule_can_be_turned_off_or_saved_again(d: Desk) -> None:
    d.set_up()
    (d.home / rs.SCHEDULE).write_text("{")
    seen = d.see()
    assert "Set the check up again" in seen.text
    assert d.p.post("/regular/save", {"crm": "hubspot", "when": "month-1", "hour": "9"}).status == 303
    assert "Every month" in d.see().text
    (d.home / rs.SCHEDULE).write_text("{")
    assert "The regular check is off" in d.press("/regular/off").text


@pytest.mark.parametrize(("typed", "why"), [
    ({"when": "month-31"}, "choose when"), ({"when": ""}, "choose when"), ({"hour": "24"}, "choose when"),
    ({"hour": ""}, "choose when"), ({"emails": ANA}, "tick the box"),
    ({"emails": "ana@rival.example", "yes": "yes"}, "not at your own company"),
    ({"emails": "ana", "yes": "yes"}, "not an email address")])  # fmt: skip
def test_a_choice_that_cannot_stand_saves_nothing(d: Desk, home: Path, typed: dict[str, str], why: str) -> None:
    d.mail_on()
    r = d.save(**typed)
    assert refused(r, 400, why) and rs.schedule(d.home) is None and not program(d, home).exists()


def test_with_no_mailbox_it_says_why_and_still_works(d: Desk) -> None:
    assert "No summary can be emailed: no email account is connected" in d.see().text
    d.mail_on(mode="draft")
    assert "not set to send" in d.see().text
    assert d.save().status == 303 and rs.schedule(d.home) is not None
    assert refused(d.save(emails=ANA, yes="yes"), 400, "not set to send")


def test_someone_elses_file_on_the_desktop_is_never_replaced(d: Desk, home: Path) -> None:
    program(d, home).write_text("my own notes")
    assert refused(d.save(), 400, "could not be made") and program(d, home).read_text() == "my own notes"


def test_with_no_desktop_the_file_goes_to_the_home_folder(d: Desk, home: Path) -> None:
    (home / "Desktop").rmdir()
    assert d.save().status == 303 and (home / program(d, home).name).is_file()


def test_a_key_that_can_write_or_another_mailbox_needs_the_program_again(d: Desk) -> None:
    d.mail_on()
    d.set_up()
    d.go("--due")
    d.save(emails=ANA, yes="yes")
    assert "One step is left" in d.see().text  # the mailbox's key is not on this computer yet
    d.world.scopes.append("tickets")
    assert d.go("--now") == rc.KEY_WRITES
    seen = d.see()
    assert "can do more than read" in seen.text and "One step is left" in seen.text
    assert "double-click the file it leaves." in seen.text and "[cut" not in seen.text  # the whole of what to do


def test_files_get_a_folder_and_no_key(tmp_path: Path, home: Path) -> None:
    d = Desk(tmp_path, "csv")
    assert "HubSpot" not in d.see().text and str(rc.files(d.w)) in d.see().text
    assert d.save(dates="dmy").status == 303 and rc.files(d.w).is_dir()
    s = rs.schedule(d.home)
    assert s and s["dates"] == "dmy" and "stay where they are" in d.see().text


def test_salesforce_says_what_its_user_may_do(tmp_path: Path, home: Path) -> None:
    assert "whose user can only read" in Desk(tmp_path, "salesforce").see().text


def test_turned_off_while_the_timer_runs_and_after_it_stopped(d: Desk, home: Path) -> None:
    d.set_up()
    d.go("--due")
    assert "deleted within an hour" in d.press("/regular/off").text and rs.schedule(d.home) is None
    assert not program(d, home, "off").exists()
    d.set_up()
    d.go("--due", now=datetime.now(UTC) - timedelta(hours=5))
    assert "The timer seems to have stopped" in d.press("/regular/off").text
    assert " off acme hubspot " in program(d, home, "off").read_text()


def test_after_a_change_too_big_to_trust_a_person_starts_again(d: Desk) -> None:
    d.set_up()
    assert d.go("--run") == 0
    d.later(days=40)
    for c in d.world.companies:
        c["properties"]["hubspot_owner_id"] = None
    assert d.go("--run") == 0
    assert "Today is the new starting point" in d.press("/regular/again").text
    assert "So much changed" not in d.see().text
    (d.out / "crm" / "hubspot" / "warehouse.db").unlink()
    assert d.p.post("/regular/again", {}).status == 303
    d.finish()
    assert "There is no copy of the CRM" in d.see().text


def test_nothing_is_answered_while_a_check_is_at_work(d: Desk) -> None:
    d.set_up()
    with sync.lock(d.home / rs.LOCK):
        assert refused(d.p.post("/regular/off", {"crm": "hubspot"}), 409, "at work on these lists")
        assert d.p.post("/close", {}).status == 200
    assert rs.schedule(d.home) is not None


def test_only_a_crm_we_know_and_not_while_the_page_works(d: Desk, monkeypatch: pytest.MonkeyPatch) -> None:
    assert refused(d.p.get("/regular"), 400, "Bring in your customers first")
    assert refused(d.p.get("/regular?crm=../x"), 400, "Choose HubSpot, Salesforce or a file")
    d.w._go("Reading HubSpot", lambda: "x")
    monkeypatch.setattr(d.w, "running", lambda: True)
    assert "Reading HubSpot" in d.see().text
