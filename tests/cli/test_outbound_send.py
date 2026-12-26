import base64
import email
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import crm, outbound
from gtm_stack import email_sending as mail
from gtm_stack.cli import connect, outbound_send
from gtm_stack.core.client import Request, Response, TransientError
from gtm_stack.crm import sync
from gtm_stack.data import warehouse
from gtm_stack.email_sending import health
from gtm_stack.outbound import by_hand, pitch
from tests.email_sending import test_mail as tm

NOW = datetime.now(UTC).replace(microsecond=0)  # the limits count from the real clock
ENV = {**tm.ENV, "HUBSPOT_TOKEN": "t"}
SEND = "/gmail/v1/users/me/messages/send"
DRAFTS = "/gmail/v1/users/me/drafts"
CONTACTS = "/crm/v3/objects/contacts/"


class Fake(tm.Fake):
    """HubSpot contacts and the mail provider on one wire. A route may be an exception to raise."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.routes |= {f"{CONTACTS}{i}": contact(f"rep@{name}.example") for i, name in PEOPLE.items()}
        self.raises = {k: v for k, v in (routes or {}).items() if isinstance(v, Exception)}
        self.routes |= {k: v for k, v in (routes or {}).items() if k not in self.raises}
        self.on_send: Callable[[], None] = lambda: None

    def send(self, request: Request, timeout: float) -> Response:
        if request.url.endswith((SEND, DRAFTS)):
            self.on_send()
        if (err := self.raises.get(urlsplit(request.url).path)) is not None:
            self.sent.append(request)
            raise err
        return super().send(request, timeout)


def contact(email: str | None, **more: str) -> tuple[int, Any]:
    return 200, {"properties": {"email": email, "hs_email_optout": None, **more}}


PEOPLE = {"11": "acme", "21": "birch", "31": "cedar"}


def world(out: Path, *, at: datetime = NOW, mode: str = "live", people: dict[str, str] | None = None,
          **settings: str) -> None:  # fmt: skip
    """A synced CRM, a plan with one lead per company, and Gmail connected for the business `acme`."""
    people = PEOPLE if people is None else people
    imp = crm.Import("hubspot")
    leads = []
    for i, name in people.items():
        crm.add_account(imp, i[0], name=name.title(), website=f"{name}.example", industry=None, employees=None,
                        region=None, owner="7")  # fmt: skip
        crm.add_contact(imp, i, account=i[0], email=f"rep@{name}.example", role="VP Sales")
        steps = outbound.write_sequence({"account": name.title(), "kind": "funding", "role": "VP Sales"})["steps"]
        leads.append({"account_id": f"hubspot:{i[0]}", "contact_id": f"hubspot:{i}", "role": "VP Sales",
                      "owner_id": None, "owner_source": "unassigned", "score": 80, "signal_id": f"s{i}",
                      "signal_kind": "funding", "steps": steps, "signal_seen_at": "x"})  # fmt: skip
    synced = out / "crm" / "hubspot"
    synced.mkdir(parents=True)
    conn = warehouse.connect(synced / "warehouse.db")
    warehouse.migrate(conn)
    sync.run(conn, "hubspot", lambda since, sink: imp, clock=lambda: at)
    conn.close()
    (out / "outbound" / "hubspot").mkdir(parents=True)
    write_plan(out, {"crm": "hubspot", "tenant": "acme", "made_at": sync.iso(NOW), "leads": leads})
    conn = db(out)
    warehouse.migrate(conn)
    tm.on(conn, "gmail", **{"mode": mode, **(tm.FOOT if mode != "preview" else {}), **settings})
    conn.close()


def db(out: Path) -> sqlite3.Connection:
    return warehouse.connect(out / "warehouse.db")


def write_plan(out: Path, plan: Any) -> None:
    (out / "outbound" / "hubspot" / "plan.json").write_text(json.dumps(plan), encoding="utf-8")


def read_plan(out: Path) -> Any:
    return json.loads((out / "outbound" / "hubspot" / "plan.json").read_text(encoding="utf-8"))


def edit(out: Path, sql: str) -> None:
    conn = warehouse.connect(out / "crm" / "hubspot" / "warehouse.db")
    with conn:
        conn.execute(sql)
    conn.close()


def run(out: Path, fake: Fake, *args: str, answer: str = "", tty: bool = True, env: dict[str, str] | None = None,
        clock: Callable[[], datetime] = lambda: NOW) -> tuple[int, str, list[str]]:  # fmt: skip
    lines: list[str] = []
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return answer

    code = outbound_send.main(["--tenant", "acme", "--crm", "hubspot", "--out", str(out), *args], env=env or ENV,
                              transport=fake, say=lines.append, ask=ask, interactive=lambda: tty, clock=clock)  # fmt: skip
    return code, "\n".join(lines), asked


def sent_to(fake: Fake) -> list[str]:
    return [email.message_from_bytes(base64.urlsafe_b64decode(json.loads(r.body or b"")["raw"]))["To"]
            for r in fake.sent if r.url.endswith(SEND)]  # fmt: skip


def record(out: Path) -> Any:
    (path,) = (out / "outbound" / "hubspot" / "sends").glob("*.json")
    return json.loads(path.read_text(encoding="utf-8"))


def ok(out: Path) -> bool:
    return bool(json.loads((out / "health" / "outbound-send-latest.json").read_text(encoding="utf-8"))["ok"])


def test_a_typed_yes_sends_exactly_the_emails_shown_and_only_once(tmp_path: Path) -> None:
    world(tmp_path)
    fake = Fake()
    code, text, asked = run(tmp_path, fake, answer="Yes 3")
    assert code == 0 and ok(tmp_path)
    assert asked == ["Type yes 3 to send these, live, from sdr@acme.example (3 emails): "]
    assert sent_to(fake) == ["rep@acme.example", "rep@birch.example", "rep@cedar.example"]
    for name in PEOPLE.values():  # each email was on screen in full: recipient, subject, body and footer
        assert f"To: rep@{name}.example\nSubject: {name.title()}: congrats on the round" in text
        assert f"I saw {name.title()} raised a new round" in text
    assert text.count("1 Main St, Springfield, IL 62701\nTo stop these emails") == 3
    kept = record(tmp_path)
    assert [e["status"] for e in kept["emails"]] == ["sent"] * 3 and kept["approved"] == 3 and kept["approved_by"]
    assert kept["emails"][0]["message_id"] == "hubspot:1.hubspot:11.0"
    assert [a["outcome"] for a in kept["audit"] if a["operation"] == "send"] == ["allowed"] * 3
    assert "rep@" not in json.dumps(kept)
    conn = db(tmp_path)
    assert ig.events(conn, "acme")[-1]["detail"] == f"3 of 3 sent, approved by {kept['approved_by']}"
    conn.close()
    again = Fake()
    code, text, asked = run(tmp_path, again, answer="yes 3")
    assert code == 0 and asked == [] and sent_to(again) == [] and "nothing to send" in text
    assert text.count("this message was already handled") == 3


@pytest.mark.parametrize("answer", ["", "yes", "yes 2", "no", "y"])
def test_any_other_answer_sends_nothing(tmp_path: Path, answer: str) -> None:
    world(tmp_path)
    fake = Fake()
    code, text, asked = run(tmp_path, fake, answer=answer)
    assert code == 1 and len(asked) == 1 and "not approved; nothing sent" in text and not ok(tmp_path)
    assert fake.writes() == [] and not (tmp_path / "outbound" / "hubspot" / "sends").exists()


def test_without_a_terminal_nothing_is_asked_and_no_address_is_printed(tmp_path: Path) -> None:
    world(tmp_path)
    fake = Fake()
    code, text, asked = run(tmp_path, fake, answer="yes 3", tty=False)
    assert code == 0 and asked == [] and fake.writes() == []
    assert "3 planned, 3 ready" in text and "run it at a terminal" in text and "@" not in text


@pytest.mark.parametrize("mode, env, why", [
    ("preview", ENV, "gmail is in preview mode"),
    ("live", {**ENV, "GTM_SENDING_MODE": "mock"}, "the kill switch"),
])  # fmt: skip
def test_preview_mode_and_the_kill_switch_show_but_never_ask(tmp_path: Path, mode: str, env: dict[str, str],
                                                             why: str) -> None:  # fmt: skip
    world(tmp_path, mode=mode)
    fake = Fake()
    code, text, asked = run(tmp_path, fake, answer="yes 3", env=env)
    assert code == 0 and asked == [] and fake.writes() == []
    assert "To: rep@acme.example" in text and why in text


def test_the_signature_and_the_logo_are_on_screen_before_the_yes(tmp_path: Path) -> None:
    world(tmp_path, mode="live", at=NOW, people=None, **tm.SIGNATURE)
    fake = Fake()
    code, text, _ = run(tmp_path, fake, "--only", "hubspot:2", answer="yes 1")
    assert code == 0 and len(fake.writes()) == 1
    assert "Ana & Co\nFounder, <Acme>\nsdr@acme.example | acme.example\n\n--\n1 Main St" in text
    assert "Logo beside the signature: https://acme.example/logo.png" in text


def test_draft_mode_puts_them_in_drafts(tmp_path: Path) -> None:
    world(tmp_path, mode="draft")
    fake = Fake()
    code, text, asked = run(tmp_path, fake, "--only", "hubspot:2", answer="yes 1")
    assert code == 0 and asked == ["Type yes 1 to put these in Drafts from sdr@acme.example (1 email): "]
    assert [urlsplit(r.url).path for r in fake.writes()] == [DRAFTS]
    assert "1 planned, 1 ready" in text and text.endswith("1 of 1 put in Drafts")


def test_the_crm_is_only_read_and_asked_for_the_opt_out(tmp_path: Path) -> None:
    world(tmp_path)
    fake = Fake({f"{CONTACTS}11": contact("rep@acme.example", hs_email_optout="true"), f"{CONTACTS}21": (404, {}),
                 f"{CONTACTS}31": contact("new@cedar.example")})  # fmt: skip
    code, text, asked = run(tmp_path, fake, answer="yes 3")
    assert code == 0 and asked == [] and fake.writes() == []
    assert "account hubspot:1: the contact opted out of email in the CRM" in text
    assert "account hubspot:2: the contact has no email address in the CRM" in text
    assert "account hubspot:3: the contact's address changed since the last sync" in text
    reads = [r for r in fake.sent if "/crm/" in r.url]
    assert [r.method for r in reads] == ["GET"] * 3
    assert parse_qs(urlsplit(reads[0].url).query)["properties"] == ["email,hs_email_optout"]


@pytest.mark.parametrize("sql, why", [
    ("UPDATE contacts SET deleted_in_crm_at = '2026-12-01T00:00:00Z' WHERE contact_id = 'hubspot:11'", "no longer in"),
    ("UPDATE accounts SET deleted_in_crm_at = '2026-12-01T00:00:00Z' WHERE account_id = 'hubspot:1'", "no longer in"),
    ("UPDATE accounts SET merged_into = 'hubspot:2' WHERE account_id = 'hubspot:1'", "no longer in"),
    ("UPDATE contacts SET account_id = 'hubspot:2' WHERE contact_id = 'hubspot:11'", "no longer in"),
    ("INSERT INTO opportunities (opp_id, account_id, stage, created_at) VALUES ('o1', 'hubspot:1', 'demo', 'x')", "open or won deal"),
    ("UPDATE accounts SET name = 'Renamed' WHERE account_id = 'hubspot:1'", "the copy fails its checks"),
])  # fmt: skip
def test_what_changed_in_the_crm_since_the_plan_drops_the_lead(tmp_path: Path, sql: str, why: str) -> None:
    world(tmp_path)
    edit(tmp_path, sql)
    fake = Fake()
    code, text, _ = run(tmp_path, fake, "--only", "hubspot:1", answer="yes 1")
    assert code == 0 and "nothing to send" in text and why in text and fake.sent == []


def test_the_senders_own_lists_and_limits_apply_across_the_batch(tmp_path: Path) -> None:
    world(tmp_path, daily_limit="1")
    conn = db(tmp_path)
    mail.suppress(conn, "acme", "rep@acme.example")
    conn.close()
    fake = Fake()
    code, text, asked = run(tmp_path, fake, answer="yes 1")
    assert code == 0 and len(asked) == 1 and sent_to(fake) == ["rep@birch.example"]
    assert "account hubspot:1: the recipient is on the do-not-email list" in text
    assert "  1 more not looked at: today's sending limit leaves no room for them" in text and "hubspot:3" not in text


@pytest.mark.parametrize("deleted", [None, "2026-12-01T00:00:00Z"])
def test_an_opt_out_on_any_record_of_theirs_counts(tmp_path: Path, deleted: str | None) -> None:
    """The CRM answers for the planned record that nobody opted out there. Another record says they did."""
    world(tmp_path)
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    imp = crm.Import("hubspot")
    crm.add_lead(imp, "99", account="1", email="REP@acme.example", phones=(), created=None, email_opt_out=True)
    crm.add_lead(imp, "98", account="1", email="rep@birch.example", phones=(), created=None)
    crm.add_lead(imp, "97", account="1", email=None, phones=("(555) 555-0101",), created=None, email_opt_out=True)
    with conn:
        warehouse.load(conn, "leads", [r | {"deleted_in_crm_at": deleted} for r in imp.tables["leads"]])
    conn.close()
    fake = Fake()
    code, text, _ = run(tmp_path, fake, answer="yes 2")
    assert code == 0 and sent_to(fake) == ["rep@birch.example", "rep@cedar.example"]
    assert "left out: account hubspot:1: they opted out in the CRM, on one of their records" in text


def test_a_long_list_reads_only_the_addresses_a_day_needs_and_names_only_some(tmp_path: Path) -> None:
    n = 4 * outbound_send.AT_ONCE
    people = {f"{k}": f"firm{k}" for k in range(1000, 1000 + n)}
    world(tmp_path, people={"11": "acme"}, daily_limit="5")
    imp = crm.Import("hubspot")
    lead = read_plan(tmp_path)["leads"][0]
    leads = []
    for i, name in people.items():
        crm.add_account(imp, i, name=name, website=f"{name}.example", industry=None, employees=None, region=None, owner="7")
        crm.add_contact(imp, i, account=i, email=f"rep@{name}.example", role="VP Sales")
        steps = outbound.write_sequence({"account": name, "kind": "funding", "role": "VP Sales"})["steps"]
        leads.append(lead | {"account_id": f"hubspot:{i}", "contact_id": f"hubspot:{i}", "steps": steps})
    conn = warehouse.connect(tmp_path / "crm" / "hubspot" / "warehouse.db")
    sync.run(conn, "hubspot", lambda since, sink: imp, clock=lambda: NOW)
    conn.close()
    write_plan(tmp_path, read_plan(tmp_path) | {"leads": leads})
    none = pitch.NAMED + 3  # the first ones have no address any more
    fake = Fake({f"{CONTACTS}{i}": contact(None if k < none else f"rep@{name}.example")
                 for k, (i, name) in enumerate(people.items())})  # fmt: skip
    code, text, _ = run(tmp_path, fake, answer="yes 5")
    assert code == 0 and len(sent_to(fake)) == 5
    assert sum(CONTACTS in r.url for r in fake.sent) == outbound_send.AT_ONCE
    assert text.count("has no email address in the CRM") == pitch.NAMED + 1
    assert "  left out: 3 more: the contact has no email address in the CRM" in text
    assert f"  {n - none - 5} more not looked at: today's sending limit leaves no room for them" in text


def test_a_deal_on_another_record_of_the_company_counts(tmp_path: Path) -> None:
    """An old CRM holds a customer twice: the deal on one record, the person on the other."""
    world(tmp_path)
    edit(tmp_path, "INSERT INTO accounts (account_id, domain, name, source_ids) VALUES "
                   "('hubspot:9', 'www.acme.example', 'Acme Inc', '[]'), ('hubspot:8', '', 'No site', '[]'), "
                   "('hubspot:7', 'facebook.com', 'Bakery', '[]')")  # fmt: skip
    edit(tmp_path, "INSERT INTO opportunities (opp_id, account_id, stage, created_at, outcome) VALUES "
                   "('o', 'hubspot:9', 'closed', 'x', 'won'), ('p', 'hubspot:8', 'd', 'x', NULL), "
                   "('q', 'hubspot:7', 'd', 'x', NULL)")  # fmt: skip
    edit(tmp_path, "UPDATE accounts SET domain = 'facebook.com' WHERE account_id = 'hubspot:2'")  # says nothing
    fake = Fake()
    code, text, _ = run(tmp_path, fake, answer="yes 2")
    assert code == 0 and "account hubspot:1: the account has an open or won deal" in text
    assert "rep@acme.example" not in sent_to(fake) and len(sent_to(fake)) == 2


def test_a_sender_that_may_send_nothing_reads_nobody(tmp_path: Path) -> None:
    world(tmp_path)
    conn = db(tmp_path)
    with conn:
        conn.execute("INSERT INTO email_pauses (tenant, provider, at, reason) VALUES ('acme', 'gmail', "
                     "'2026-12-01T00:00:00Z', 'too many bounces')")
    conn.close()
    fake = Fake()
    code, text, asked = run(tmp_path, fake, answer="yes 3")
    assert code == 0 and asked == [] and fake.sent == [] and text.count("sending is paused: too many bounces") == 3


def test_one_person_with_two_contact_records_gets_one_email(tmp_path: Path) -> None:
    world(tmp_path, people={"11": "acme", "21": "acme"})
    fake = Fake({f"{CONTACTS}21": contact("rep@acme.example")})
    code, text, _ = run(tmp_path, fake, answer="yes 1")
    assert code == 0 and sent_to(fake) == ["rep@acme.example"] and "already in this batch" in text
    write_plan(tmp_path, {**read_plan(tmp_path), "leads": read_plan(tmp_path)["leads"][1:]})
    again = Fake({f"{CONTACTS}21": contact("rep@acme.example")})
    assert "emailed in the last 30 days" in run(tmp_path, again, answer="yes 1")[1] and sent_to(again) == []


@pytest.mark.parametrize("route, status, sent, told", [
    ((400, {}), "failed", 2, "0 of 3 sent"),  # one could be about that message; two in a row are not
    ((422, {}), "failed", 2, "0 of 3 sent"),
    ((401, {}), "failed", 1, "fix the cause"),
    (TransientError("timeout"), "unknown", 1, "check the sending mailbox"),
])  # fmt: skip
def test_a_send_that_fails_stops_the_batch_or_is_refused_twice(
        tmp_path: Path, route: Any, status: str, sent: int, told: str) -> None:  # fmt: skip
    world(tmp_path)
    fake = Fake({SEND: route})
    code, text, _ = run(tmp_path, fake, answer="yes 3")
    assert code == 1 and len(fake.writes()) == sent and told in text and not ok(tmp_path)
    assert [e["status"] for e in record(tmp_path)["emails"]] == [status] * sent
    again = Fake()  # a refused message can go again; one that may have gone out never does
    left = 3 if status == "failed" else 2
    assert run(tmp_path, again, answer=f"yes {left}")[0] == 0 and len(sent_to(again)) == left


def test_turning_the_provider_off_stops_a_batch_in_flight(tmp_path: Path) -> None:
    world(tmp_path)
    fake = Fake()

    def off() -> None:
        conn = db(tmp_path)
        ig.disable(conn, "acme", "gmail")
        conn.close()

    fake.on_send = off
    code, text, _ = run(tmp_path, fake, answer="yes 3")
    assert code == 1 and len(sent_to(fake)) == 1 and "stopped: gmail was turned off or changed" in text


def test_a_pause_that_lands_mid_batch_skips_the_rest(tmp_path: Path) -> None:
    world(tmp_path)
    fake = Fake()

    def pause() -> None:
        conn = db(tmp_path)
        with conn:
            conn.execute("INSERT OR IGNORE INTO email_pauses VALUES ('acme', 'gmail', 'x', 'too many bounces')")
        assert health.paused(conn, "acme")
        conn.close()

    fake.on_send = pause
    code, text, _ = run(tmp_path, fake, answer="yes 3")
    assert code == 1 and len(sent_to(fake)) == 1 and text.count("sending is paused: too many bounces") == 2


def test_the_yes_covers_no_more_calls_than_emails_shown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    world(tmp_path)
    seen: list[bool] = []
    real = mail.Mailer.send

    def spy(self: mail.Mailer, m: mail.Message) -> mail.Outcome:
        out = real(self, m)
        assert self.approve is not None
        action = guard.Action("gmail", "send", "POST", "https://gmail.googleapis.com" + SEND)
        if not seen:
            seen.extend([self.approve(action), self.approve(action)])
        return out

    monkeypatch.setattr(mail.Mailer, "send", spy)
    code, text, _ = run(tmp_path, Fake(), answer="yes 3")
    # Two extra calls spent the other emails' approvals, so the guard refused it.
    assert code == 1 and seen == [True, True] and "refused: account hubspot:2: not approved by a person" in text
    assert "hubspot:3" not in text.split("refused: ")[1]  # a refusal stops the batch


def test_a_crash_mid_batch_still_leaves_the_record(tmp_path: Path) -> None:
    world(tmp_path)
    fake = Fake()

    def crash() -> None:
        if fake.writes():
            raise KeyboardInterrupt

    fake.on_send = crash
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, fake, answer="yes 3")
    assert [e["status"] for e in record(tmp_path)["emails"]] == ["sent", "unknown"]
    again = Fake()
    assert run(tmp_path, again, answer="yes 1")[0] == 0 and sent_to(again) == ["rep@cedar.example"]


def test_an_approval_left_open_for_over_an_hour_is_refused(tmp_path: Path) -> None:
    world(tmp_path)
    times = iter([NOW, NOW + timedelta(minutes=61)])
    fake = Fake()
    code, text, _ = run(tmp_path, fake, answer="yes 3", clock=lambda: next(times))
    assert code == 1 and "open for over an hour" in text and fake.writes() == []


def bad_plan(**change: Any) -> Callable[[Path], None]:
    return lambda out: write_plan(out, {**read_plan(out), **change})


def drop_lead_field(out: Path) -> None:
    plan = read_plan(out)
    del plan["leads"][0]["steps"]
    write_plan(out, plan)


def number_id(out: Path) -> None:
    plan = read_plan(out)
    plan["leads"][0]["account_id"] = 5
    write_plan(out, plan)


@pytest.mark.parametrize("break_it, why", [
    (lambda out: (out / "outbound" / "hubspot" / "plan.json").unlink(), "no outbound plan yet"),
    (lambda out: write_plan(out, []), "can't be read"),
    (drop_lead_field, "can't be read"),
    (number_id, "can't be read"),
    (bad_plan(crm="salesforce"), "is not for hubspot and acme"),
    (bad_plan(tenant="globex"), "is not for hubspot and acme"),
    (bad_plan(made_at=sync.iso(NOW - timedelta(hours=25))), "older than 24 hours"),
    (bad_plan(made_at=sync.iso(NOW + timedelta(hours=1))), "older than 24 hours"),
])  # fmt: skip
def test_a_plan_that_is_missing_wrong_or_old_is_refused(tmp_path: Path, break_it: Any, why: str) -> None:
    world(tmp_path)
    break_it(tmp_path)
    fake = Fake()
    code, text, asked = run(tmp_path, fake, answer="yes 3")
    assert code == 1 and "outbound-send: refused: " in text and why in text and asked == [] and fake.sent == []


def test_an_old_sync_is_refused(tmp_path: Path) -> None:
    world(tmp_path, at=NOW - timedelta(hours=25))
    assert "the last good hubspot sync is older than 24 hours" in run(tmp_path, Fake())[1]


def test_an_account_that_is_not_in_the_plan_is_refused(tmp_path: Path) -> None:
    world(tmp_path)
    assert "no lead to send for: hubspot:9" in run(tmp_path, Fake(), "--only", "hubspot:9")[1]


def test_no_provider_a_refused_crm_token_or_a_second_run_stops_it(tmp_path: Path) -> None:
    world(tmp_path)
    code, text, _ = run(tmp_path, Fake({f"{CONTACTS}11": (401, {})}), answer="yes 3")
    assert code == 1 and "refused: hubspot contacts: token expired or invalid" in text
    with sync.lock(tmp_path / "outbound" / "send.lock"):
        assert "another run is using this" in run(tmp_path, Fake(), answer="yes 3")[1]
    conn = db(tmp_path)
    ig.disable(conn, "acme", "gmail")
    conn.close()
    assert "refused: no email provider is on" in run(tmp_path, Fake(), answer="yes 3")[1]


def test_a_refusal_about_one_message_lets_the_rest_go(tmp_path: Path) -> None:
    world(tmp_path)
    fake = Fake({SEND: (400, {})})

    def recover() -> None:
        if fake.writes():
            fake.routes[SEND] = (200, {"id": "g"})

    fake.on_send = recover
    code, text, _ = run(tmp_path, fake, answer="yes 3")
    assert code == 1 and "2 of 3 sent" in text and "stopped" not in text


def test_best_scores_go_first_and_skip_leaves_one_out(tmp_path: Path) -> None:
    world(tmp_path)
    plan = read_plan(tmp_path)
    plan["leads"][2]["score"] = 99
    write_plan(tmp_path, plan)
    fake = Fake()
    code, _, asked = run(tmp_path, fake, "--skip", "hubspot:1", answer="yes 2")
    assert code == 0 and len(asked) == 1 and sent_to(fake) == ["rep@cedar.example", "rep@birch.example"]


def test_the_company_limit_counts_the_batch(tmp_path: Path) -> None:
    world(tmp_path, people={"11": "acme", "21": "eu.acme"}, domain_daily_limit="1")
    fake = Fake({f"{CONTACTS}21": contact("rep@eu.acme.example")})
    code, text, _ = run(tmp_path, fake, answer="yes 1")
    assert code == 0 and sent_to(fake) == ["rep@acme.example"]
    assert "account hubspot:2: the limit for the recipient's company in the last 24 hours is spent" in text


@pytest.mark.parametrize("days, ready", [(29, 0), (31, 1)])
def test_an_address_rests_30_days(tmp_path: Path, days: int, ready: int) -> None:
    world(tmp_path, people={"11": "acme"})
    conn = db(tmp_path)
    with conn:
        conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                     "('acme', 'older', 'gmail', ?, 'live', ?, 'sent')",
                     (sync.iso(NOW - timedelta(days=days)), mail.email_hash("rep@acme.example")))  # fmt: skip
    conn.close()
    assert f"1 planned, {ready} ready" in run(tmp_path, Fake(), tty=False)[1]


def test_ctrl_d_at_the_question_is_a_no(tmp_path: Path) -> None:
    world(tmp_path)
    lines: list[str] = []

    def ask(prompt: str) -> str:
        raise EOFError

    fake = Fake()
    code = outbound_send.main(["--tenant", "acme", "--crm", "hubspot", "--out", str(tmp_path)], env=ENV,
                              transport=fake, say=lines.append, ask=ask, interactive=lambda: True,
                              clock=lambda: NOW)  # fmt: skip
    assert code == 1 and lines[-1] == "outbound-send: not approved; nothing sent" and fake.writes() == []


def test_a_salesforce_plan_sends_too(tmp_path: Path) -> None:
    ident = "003000000000001AAA"
    imp = crm.Import("salesforce")
    crm.add_account(imp, "001", name="Acme", website="acme.example", industry=None, employees=None, region=None,
                    owner="7")  # fmt: skip
    crm.add_contact(imp, ident, account="001", email="rep@acme.example", role="VP Sales")
    world(tmp_path, people={"11": "acme"})
    folder = tmp_path / "crm" / "salesforce"
    folder.mkdir()
    conn = warehouse.connect(folder / "warehouse.db")
    warehouse.migrate(conn)
    sync.run(conn, "salesforce", lambda since, sink: imp, clock=lambda: NOW)
    conn.close()
    plan = read_plan(tmp_path) | {"crm": "salesforce"}
    plan["leads"][0] |= {"account_id": "salesforce:001", "contact_id": f"salesforce:{ident}"}
    (tmp_path / "outbound" / "salesforce").mkdir()
    (tmp_path / "outbound" / "salesforce" / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    person = {"Id": ident, "Email": "rep@acme.example", "HasOptedOutOfEmail": False}
    fake = Fake({"/services/data/v61.0/query": (200, {"records": [person], "done": True, "totalSize": 1})})
    env = {**ENV, "SALESFORCE_INSTANCE_URL": "https://acme.my.salesforce.com", "SALESFORCE_ACCESS_TOKEN": "t"}
    code, _, _ = run(tmp_path, fake, "--crm", "salesforce", answer="yes 1", env=env)
    assert code == 0 and sent_to(fake) == ["rep@acme.example"]


# --- follow-ups -------------------------------------------------------------------------------------------------


def later(out: Path, days: float, *, checked: bool = True) -> None:
    """Let `days` pass: what was sent moves back in time, and the replies are marked checked today."""
    conn = db(out)
    with conn:
        for table, column in (("email_sends", "at"), ("email_sequences", "started_at"), ("email_events", "at")):
            for row in conn.execute(f"SELECT rowid AS r, {column} AS at FROM {table}").fetchall():
                conn.execute(f"UPDATE {table} SET {column} = ? WHERE rowid = ?",
                             (sync.iso(sync.when(row["at"]) - timedelta(days=days)), row["r"]))  # fmt: skip
        if checked:
            ig.log_event(conn, "acme", "gmail", mail.REPLIES_CHECKED)
    conn.close()


def started(out: Path, **settings: Any) -> None:
    world(out, **settings)
    assert run(out, Fake(), answer="yes 3")[0] == 0


def follow(out: Path, n: int = 3, fake: Fake | None = None) -> tuple[int, str, Fake]:
    fake = fake or Fake()
    code, text, _ = run(out, fake, "--follow-ups", answer=f"yes {n}")
    return code, text, fake


def test_follow_ups_go_out_on_their_days_each_after_a_yes_and_once(tmp_path: Path) -> None:
    started(tmp_path)
    (tmp_path / "outbound" / "hubspot" / "plan.json").unlink()  # the plan may be long gone
    later(tmp_path, 2)
    assert "0 due, 0 ready" in follow(tmp_path)[1]
    later(tmp_path, 1.1)
    code, text, fake = follow(tmp_path)
    assert code == 0 and sent_to(fake) == ["rep@acme.example", "rep@birch.example", "rep@cedar.example"]
    assert "--- 1 of 3: follow-up, day 3, account hubspot:1" in text and "Subject: Following up: Acme" in text
    assert "To stop these emails, unsubscribe" in text
    assert "0 due" in follow(tmp_path)[1]  # the next waits 4 days from this one
    later(tmp_path, 4.1)
    code, text, fake = follow(tmp_path)
    assert code == 0 and len(sent_to(fake)) == 3 and "follow-up, day 7" in text and "My last note" in text
    later(tmp_path, 10)
    assert "0 due" in follow(tmp_path)[1]  # finished


AI = "Let's dive in."


def test_a_first_email_that_sounds_like_ai_is_held_at_the_send_too(tmp_path: Path) -> None:
    world(tmp_path)
    plan = read_plan(tmp_path)
    for lead in plan["leads"]:
        lead["steps"][0]["body"] += AI
    plan["leads"][0]["wording_ok"] = ["let's dive"]
    write_plan(tmp_path, plan)
    fake = Fake()
    code, text, _ = run(tmp_path, fake, answer="yes 1")
    assert code == 0 and len(sent_to(fake)) == 1 and text.count('it sounds like AI: "let\'s dive". To send it') == 2


def test_a_running_follow_up_that_sounds_like_ai_waits_for_a_yes_to_the_words(tmp_path: Path) -> None:
    started(tmp_path)
    conn = db(tmp_path)  # started before the check, with other words in its follow-up
    with conn:
        for r in conn.execute("SELECT rowid AS r, lead FROM email_sequences").fetchall():
            lead = json.loads(r["lead"])
            lead["steps"][1]["body"] = AI
            del lead["wording_ok"]
            conn.execute("UPDATE email_sequences SET lead = ? WHERE rowid = ?", (json.dumps(lead), r["r"]))
    conn.close()
    later(tmp_path, 3.1)
    code, text, fake = follow(tmp_path)
    assert code == 0 and sent_to(fake) == [] and text.count("ARGS=\"--wording-ok 'those words'\"") == 3
    fake = Fake()
    assert run(tmp_path, fake, "--follow-ups", "--wording-ok", "Let’s dive", answer="yes 3")[0] == 0
    assert len(sent_to(fake)) == 3


def test_a_late_follow_up_pushes_the_next_one_back(tmp_path: Path) -> None:
    started(tmp_path)
    later(tmp_path, 9)
    assert "follow-up, day 3" in follow(tmp_path)[1]
    later(tmp_path, 3.9)
    assert "0 due" in follow(tmp_path)[1]


def test_a_reply_an_opt_out_or_a_deal_ends_the_sequence(tmp_path: Path) -> None:
    started(tmp_path)
    conn = db(tmp_path)
    health.record(conn, "acme", "gmail", "reply", address="Rep@acme.example")
    health.record(conn, "acme", "gmail", "unsubscribe", address="rep@birch.example")
    conn.close()
    edit(tmp_path, "INSERT INTO opportunities (opp_id, account_id, stage, created_at) VALUES ('o', 'hubspot:3', 'd', 'x')")
    later(tmp_path, 3.1)
    code, text, fake = follow(tmp_path)
    assert code == 0 and fake.writes() == []
    assert "account hubspot:1: the contact replied, or an email to them bounced" in text
    assert "account hubspot:2: the recipient is on the do-not-email list" in text
    assert "account hubspot:3: the account has an open or won deal" in text


def test_follow_ups_wait_until_replies_were_checked_today(tmp_path: Path) -> None:
    started(tmp_path)
    later(tmp_path, 3.1, checked=False)
    code, text, fake = follow(tmp_path)
    assert code == 1 and "then run replies-checked" in text and fake.sent == []


def test_a_draft_or_a_lost_answer_is_never_followed_up(tmp_path: Path) -> None:
    started(tmp_path)
    later(tmp_path, 3.1)
    assert follow(tmp_path, fake=Fake({SEND: TransientError("timeout")}))[0] == 1  # acme's: unknown
    later(tmp_path, 4.1)
    text = follow(tmp_path, 2)[1]
    assert "account hubspot:1: its last email isn't known to be sent" in text and "3 due" not in text


def test_first_emails_left_in_drafts_start_no_sequence(tmp_path: Path) -> None:
    started(tmp_path, mode="draft")
    later(tmp_path, 3.1)
    assert "0 due" in follow(tmp_path)[1]


def test_a_sequence_ends_after_30_days_and_stays_with_its_first_address(tmp_path: Path) -> None:
    started(tmp_path)
    later(tmp_path, 3.1)
    edit(tmp_path, f"UPDATE contacts SET email_hash = '{mail.email_hash('new@acme.example')}' "
                   "WHERE contact_id = 'hubspot:11'")  # fmt: skip
    code, text, fake = follow(tmp_path, 2, Fake({f"{CONTACTS}11": contact("new@acme.example")}))
    assert code == 0 and "account hubspot:1: the contact's address changed since the first email" in text
    assert sent_to(fake) == ["rep@birch.example", "rep@cedar.example"]
    later(tmp_path, 28)
    assert "0 due" in follow(tmp_path)[1]


def test_replies_checked_is_marked_from_the_command_line(tmp_path: Path) -> None:
    world(tmp_path)
    said: list[str] = []
    args = ["--db", str(tmp_path / "warehouse.db"), "--tenant", "acme", "replies-checked"]
    assert connect.run(args, transport=Fake(), env=ENV, say=said.append) == 0
    assert said == ["gmail: replies marked recorded; follow-ups may go out for the next 24 hours"]


def test_replies_can_be_marked_checked_for_a_provider_used_before(tmp_path: Path) -> None:
    world(tmp_path)
    said: list[str] = []
    args = ["--db", str(tmp_path / "warehouse.db"), "--tenant", "acme", "replies-checked", "--provider", "sendgrid"]
    assert connect.run(args, transport=Fake(), env=ENV, say=said.append) != 0
    assert "nothing was sent through sendgrid" in said[-1]
    conn = db(tmp_path)
    with conn:
        conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                     "('acme', 'm1', 'sendgrid', '2026-12-01T12:00:00Z', 'live', 'x', 'sent')")  # fmt: skip
    conn.close()
    assert connect.run(args, transport=Fake(), env=ENV, say=said.append) == 0
    assert said[-1] == "sendgrid: replies marked recorded"
    conn = db(tmp_path)
    assert by_hand.last_mark(conn, "acme", "sendgrid", mail.REPLIES_CHECKED)
    assert not by_hand.last_mark(conn, "acme", "gmail", mail.REPLIES_CHECKED)
    conn.close()


def test_an_answer_recorded_while_the_question_is_open_stops_that_one(tmp_path: Path) -> None:
    started(tmp_path)
    later(tmp_path, 3.1)
    fake = Fake()

    def record_reply() -> None:
        conn = db(tmp_path)
        health.record(conn, "acme", "gmail", "reply", address="rep@birch.example")
        conn.close()

    fake.on_send = record_reply
    code, text, _ = follow(tmp_path, fake=fake)
    assert code == 1 and sent_to(fake) == ["rep@acme.example", "rep@cedar.example"]
    assert "skipped: account hubspot:2: the contact replied" in text


@pytest.mark.parametrize("kind", ["reply", "bounce_soft"])
def test_a_reply_without_the_tag_earlier_that_day_or_a_soft_bounce_counts(tmp_path: Path, kind: str) -> None:
    world(tmp_path, people={"11": "acme"})
    tagged = Fake({f"{CONTACTS}11": contact("rep+crm@acme.example")})
    edit(tmp_path, f"UPDATE contacts SET email_hash = '{mail.email_hash('rep+crm@acme.example')}'")
    conn = db(tmp_path)
    health.record(conn, "acme", "gmail", kind, address="rep@acme.example",
                  at=NOW.replace(hour=0, minute=0, second=0))  # fmt: skip
    conn.close()
    assert run(tmp_path, tagged, answer="yes 1")[0] == 0 and len(sent_to(tagged)) == 1
    later(tmp_path, 4)
    code, text, _ = follow(tmp_path, 1, tagged)
    assert code == 0 and "the contact replied, or an email to them bounced" in text and len(sent_to(tagged)) == 1


def test_a_changed_provider_is_not_trusted_with_the_old_ones_replies(tmp_path: Path) -> None:
    started(tmp_path)
    later(tmp_path, 3.1)
    conn = db(tmp_path)
    with conn:
        conn.execute("UPDATE email_sends SET provider = 'outlook_mail'")
    conn.close()
    text = follow(tmp_path)[1]
    assert text.count("the email before it went out through outlook_mail") == 3


def test_skipping_an_account_that_is_not_due_is_fine(tmp_path: Path) -> None:
    started(tmp_path)
    later(tmp_path, 3.1)
    fake = Fake()
    code, _, _ = run(tmp_path, fake, "--follow-ups", "--skip", "hubspot:9", "--skip", "hubspot:1", answer="yes 2")
    assert code == 0 and len(sent_to(fake)) == 2
