"""The summary goes to the business's own people and nobody else, whatever address someone types."""

from __future__ import annotations

import base64
import email
import json
import sqlite3
from collections.abc import Iterator
from functools import partial
from typing import Any

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import email_sending as mail
from gtm_stack.core.client import Monitor, Request, Response
from gtm_stack.data import warehouse
from gtm_stack.email_sending import notice
from gtm_stack.email_sending import suppression as sup
from tests.email_sending.test_mail import ENV, LIVE, SIGNATURE, Fake, on

FROM = "sdr@acme.example"


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def send(conn: sqlite3.Connection, fake: Any, *to: str, env: dict[str, str] | None = None, said_yes_to: str = FROM,
         audit: guard.ListAudit | None = None) -> tuple[list[str], int]:  # fmt: skip
    client = partial(ig.client, transport=fake, audit=audit or guard.ListAudit(), monitor=Monitor(), env=ENV,
                     sleep=lambda s: None)  # fmt: skip
    return notice.send(conn, "acme", to, "GTM Stack checked HubSpot", "3 new problems.\n\nNothing was changed.",
                       client=client, env=ENV if env is None else env, said_yes_to=said_yes_to)  # fmt: skip


def test_each_person_gets_their_own_email_with_no_outreach_footer_or_signature(conn: sqlite3.Connection) -> None:
    fake, audit = Fake(), guard.ListAudit()
    on(conn, "gmail", **LIVE, **SIGNATURE)
    assert send(conn, fake, "ana@acme.example", "ray@mail.acme.example", audit=audit) == ([], 0)
    got = [email.message_from_bytes(base64.urlsafe_b64decode(raw_of(r))) for r in fake.writes()]
    assert [m["To"] for m in got] == ["ana@acme.example", "ray@mail.acme.example"]
    body = got[0].as_string()
    assert "3 new problems." in body and "Main St" not in body and "Founder" not in body and "opt" not in body.lower()
    assert sum(r["operation"] == "send" and r["outcome"] == "allowed" for r in audit.records) == 2
    assert conn.execute("SELECT count(*) FROM email_sends").fetchone()[0] == 0  # not counted as outreach


def raw_of(r: Request) -> bytes:
    raw: str = json.loads(r.body or b"")["raw"]
    return raw.encode()


@pytest.mark.parametrize(("to", "why"), [
    (["ana@other.example"], "address 1 is not at your own company"),
    (["ana@acme.example", "ana@acme.example.evil.test"], "address 2 is not at your own company"),
    (["ana@notacme.example"], "not at your own company"), (["ana"], "not an email address"),
    (["ana@acme.example\nBcc: x@y.example"], "not an email address"), (["=?utf-8?q?ana?=@acme.example"], "not an email"),
    ([], "give 1 to 5"), ([f"p{i}@acme.example" for i in range(6)], "give 1 to 5")])  # fmt: skip
def test_a_stranger_or_a_bad_address_gets_nothing(conn: sqlite3.Connection, to: list[str], why: str) -> None:
    fake = Fake()
    on(conn, "gmail", **LIVE)
    with pytest.raises(mail.MailError, match=why) as err:
        send(conn, fake, *to)
    assert fake.writes() == [] and "@" not in str(err.value)


def test_with_a_webmail_sender_only_the_sender_can_get_it(conn: sqlite3.Connection) -> None:
    own = "ana.ruiz@gmail.com"
    fake = Fake({"/gmail/v1/users/me/profile": (200, {"emailAddress": own})})
    on(conn, "gmail", fake, **{**LIVE, "from": own})
    assert send(conn, fake, own.upper(), said_yes_to=own) == ([], 0)
    with pytest.raises(mail.MailError, match="not at your own company"):
        send(conn, fake, "someone.else@gmail.com", said_yes_to=own)


def test_everything_that_stops_sending_stops_this_too(conn: sqlite3.Connection) -> None:
    fake = Fake()
    with pytest.raises(mail.MailError, match="no email account is connected"):
        send(conn, fake, "ana@acme.example")
    on(conn, "gmail", **LIVE)
    with pytest.raises(mail.MailError, match="account changed"):
        send(conn, fake, "ana@acme.example", said_yes_to="old@acme.example")
    for held in ({}, {"GTM_SENDING_MODE": "off"}):
        with pytest.raises(mail.MailError):
            send(conn, fake, "ana@acme.example", env=held)
    with conn:
        conn.execute("INSERT INTO email_pauses VALUES ('acme', 'gmail', '2026-12-26T00:00:00Z', 'x')")
    with pytest.raises(mail.MailError, match="paused"):
        send(conn, fake, "ana@acme.example")
    with conn:
        sup.put(conn, "acme", sup.entry(reason="unsubscribe", address="ana@acme.example"))
    with pytest.raises(mail.MailError, match="do-not-email"):
        send(conn, fake, "ana@acme.example")
    assert fake.writes() == []


def test_a_mailbox_that_only_drafts_sends_none(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **{**LIVE, "mode": "draft"})
    with pytest.raises(mail.MailError, match="not set to send"):
        send(conn, Fake(), "ana@acme.example")


@pytest.mark.parametrize(("status", "body", "want"), [(400, {}, (["ana@acme.example"], 0)), (500, {}, ([], 1)),
                                                     (200, b"<html>", ([], 1))])  # fmt: skip
def test_only_one_that_surely_did_not_go_out_is_said_to_be_missed(conn: sqlite3.Connection, status: int, body: Any,
                                                                  want: tuple[list[str], int]) -> None:  # fmt: skip
    on(conn, "gmail", **LIVE)
    fake = Fake({"/gmail/v1/users/me/messages/send": (status, body)})
    assert send(conn, fake, "ana@acme.example") == want and len(fake.writes()) == 1


def test_no_answer_at_all_is_not_sent_twice(conn: sqlite3.Connection) -> None:
    class Dead(Fake):
        def send(self, request: Request, timeout: float) -> Response:
            if request.url.endswith("/messages/send"):
                self.sent.append(request)
                raise TimeoutError
            return super().send(request, timeout)

    on(conn, "gmail", **LIVE)
    dead = Dead()
    assert send(conn, dead, "ana@acme.example") == ([], 1) and len(dead.writes()) == 1
