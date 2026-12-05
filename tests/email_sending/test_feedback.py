"""Bounce and complaint reports saved from the mailbox: delivery status notifications and ARF feedback reports."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from email.parser import BytesParser
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from gtm_stack.cli import connect as cli
from gtm_stack.data import warehouse
from gtm_stack.email_sending import feedback as fb
from gtm_stack.email_sending import health
from tests.email_sending.test_mail_health import ENV, LIVE, Fake, on, sent


def dsn(*recipients: str, mid: str = "<n1@mx.example>", date: str = "Tue, 01 Dec 2026 10:00:00 +0000") -> bytes:
    blocks = "\n".join(f"\n{r}" for r in recipients)
    return f"""From: Mail Delivery System <mailer-daemon@mx.example>
To: sdr@acme.example
Subject: Undelivered Mail Returned to Sender
Message-ID: {mid}
Date: {date}
MIME-Version: 1.0
Content-Type: multipart/report; report-type=delivery-status; boundary="B"

--B
Content-Type: text/plain

The message could not be delivered.

--B
Content-Type: message/delivery-status

Reporting-MTA: dns; mx.example
{blocks}

--B--
""".encode()


def rcpt(address: str, action: str = "failed", status: str = "5.1.1", diag: str = "") -> str:
    lines = [f"Final-Recipient: rfc822; {address}", f"Action: {action}"]
    lines += [f"Status: {status}"] if status else []
    lines += [f"Diagnostic-Code: smtp; {diag}"] if diag else []
    return "\n".join(lines)


def arf(fields: str, original: str = "message/rfc822", inner: str = "To: jane@corp.example\nSubject: hi\n\nbody\n",
        mid: str = "<r1@fbl.example>") -> bytes:  # fmt: skip
    return f"""From: feedback@fbl.example
To: abuse@acme.example
Subject: Abuse report
Message-ID: {mid}
Date: Wed, 02 Dec 2026 09:00:00 +0000
MIME-Version: 1.0
Content-Type: multipart/report; report-type=feedback-report; boundary="F"

--F
Content-Type: text/plain

A recipient marked a message as spam.

--F
Content-Type: message/feedback-report

{fields}

--F
Content-Type: {original}

{inner}
--F--
""".encode()


# --- classifying status codes ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("status, kind", [
    ("5.1.1", "bounce_hard"), ("5.1.2", "bounce_hard"), ("5.1.10", "bounce_hard"), ("5.0.0", "bounce_hard"),
    ("5.2.1", "bounce_hard"), ("5.4.4", "bounce_hard"),
    ("5.2.2", "bounce_soft"), ("5.4.1", "bounce_soft"), ("5.7.1", "bounce_soft"), ("5.3.4", "bounce_soft"),
    ("4.2.2", "bounce_soft"), ("4.4.7", "bounce_soft"),
    ("2.0.0", None), ("bad", None), ("", None), ("6.1.1", None),
])  # fmt: skip
def test_hard_only_when_the_address_or_domain_itself_is_bad(status: str, kind: str | None) -> None:
    assert fb.classify(status) == kind


@given(st.integers(0, 999), st.integers(0, 999))
def test_every_temporary_failure_is_soft(subject: int, detail: int) -> None:
    assert fb.classify(f"4.{subject}.{detail}") == "bounce_soft"


@given(st.integers(0, 999))
def test_every_bad_address_status_is_hard(detail: int) -> None:
    assert fb.classify(f"5.1.{detail}") == "bounce_hard"


# --- delivery status notifications ----------------------------------------------------------------------------------


def test_each_failed_recipient_is_one_bounce() -> None:
    got = fb.read(dsn(rcpt("jane@corp.example"), rcpt("john@corp.example", status="4.2.2"),
                      rcpt("ok@corp.example", action="delivered", status="2.0.0"),
                      rcpt("later@corp.example", action="delayed", status="4.4.1")))  # fmt: skip
    assert [(f.kind, f.address, f.code) for f in got] == [("bounce_hard", "jane@corp.example", "5.1.1"),
                                                         ("bounce_soft", "john@corp.example", "4.2.2")]  # fmt: skip
    assert got[0].at == datetime(2026, 12, 1, 10, tzinfo=UTC)
    assert got[0].event_id != got[1].event_id and got[0].event_id.startswith("dsn:")


@pytest.mark.parametrize("status, diag, code", [
    ("", "550 5.1.1 <jane@corp.example>: user unknown", "5.1.1"),
    ("x", "550 no such user", "5.0.0"),
    ("", "452 too many recipients", "4.0.0"),
])  # fmt: skip
def test_a_missing_status_is_read_from_the_diagnostic(status: str, diag: str, code: str) -> None:
    [got] = fb.read(dsn(rcpt("jane@corp.example", status=status, diag=diag)))
    assert got.code == code


def test_a_recipient_with_no_readable_code_or_address_is_kept_honest() -> None:
    assert fb.read(dsn(rcpt("jane@corp.example", status="", diag="no code here"))) == []
    [got] = fb.read(dsn(rcpt("not an address")))
    assert got.address is None


def test_the_same_report_gives_the_same_ids_and_no_message_id_hashes_the_bytes() -> None:
    assert fb.read(dsn(rcpt("jane@corp.example")))[0].event_id == fb.read(dsn(rcpt("jane@corp.example")))[0].event_id
    a = fb.read(dsn(rcpt("jane@corp.example"), mid="", date="not a date"))[0]
    assert a.at is None and a.event_id != fb.read(dsn(rcpt("jane@corp.example")))[0].event_id


# --- spam complaints (ARF) ------------------------------------------------------------------------------------------


def test_a_complaint_names_its_recipient_and_type() -> None:
    [got] = fb.read(arf("Feedback-Type: abuse\nUser-Agent: fbl/1\nVersion: 1\nOriginal-Rcpt-To: <jane@corp.example>\n"
                        "Arrival-Date: Wed, 02 Dec 2026 08:00:00 +0000"))  # fmt: skip
    assert (got.kind, got.address, got.code) == ("complaint", "jane@corp.example", "abuse")
    assert got.at == datetime(2026, 12, 2, 8, tzinfo=UTC) and got.event_id.startswith("arf:")


@pytest.mark.parametrize("original, inner", [
    ("message/rfc822", "To: Jane <jane@corp.example>\nSubject: hi\n\nbody\n"),
    ("text/rfc822-headers", "To: jane@corp.example\nSubject: hi\n"),
])  # fmt: skip
def test_without_original_rcpt_to_the_original_message_names_the_recipient(original: str, inner: str) -> None:
    [got] = fb.read(arf("Feedback-Type: fraud", original, inner))
    assert got.address == "jane@corp.example" and got.at == datetime(2026, 12, 2, 9, tzinfo=UTC)


def test_a_redacted_complaint_has_no_address() -> None:
    [got] = fb.read(arf("Feedback-Type: abuse\nOriginal-Rcpt-To: redacted", inner="To: redacted\n\nbody\n"))
    assert got.address is None


@pytest.mark.parametrize("kind", ["not-spam", "auth-failure"])
def test_not_spam_and_auth_failure_reports_are_skipped(kind: str) -> None:
    assert fb.read(arf(f"Feedback-Type: {kind}\nOriginal-Rcpt-To: jane@corp.example")) == []


@pytest.mark.parametrize("raw, why", [
    (b"From: a@b.example\nSubject: hi\n\nplain mail", "it is not multipart/report"),
    (b'Content-Type: multipart/report; boundary="X"\n\n--X\nContent-Type: text/plain\n\nhi\n--X--\n',
     "no delivery-status or feedback-report part"),
    (arf("User-Agent: x"), "has no Feedback-Type"),
    (b"x" * (fb.MAX_BYTES + 1), "over 10 MB"),
    (dsn().replace(b"Reporting-MTA: dns; mx.example\n", b""), "has no recipient"),
])  # fmt: skip
def test_what_is_not_a_report_is_refused(raw: bytes, why: str) -> None:
    with pytest.raises(fb.FeedbackError, match=why):
        fb.read(raw)


def test_an_empty_feedback_report_is_refused() -> None:
    raw = b'Content-Type: multipart/report; boundary="X"\n\n--X\nContent-Type: message/feedback-report\n\n--X--\n'
    with pytest.raises(fb.FeedbackError, match="no Feedback-Type"):
        fb.read(raw)
    assert fb._blocks(BytesParser().parsebytes(b"Content-Type: text/plain\n\nhi")) == []


# --- recording them from saved files --------------------------------------------------------------------------------


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def test_command_line_records_bounces_and_complaints_from_files(tmp_path: Path) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()
    files = {"bounce.eml": dsn(rcpt("jane@corp.example"), rcpt("john@corp.example", status="4.2.2")),
             "complaint.eml": arf("Feedback-Type: abuse\nOriginal-Rcpt-To: ann@corp.example"),
             "hidden.eml": arf("Feedback-Type: abuse", inner="To: redacted\n\nx\n"),
             "notspam.eml": arf("Feedback-Type: not-spam"), "plain.eml": b"Subject: hi\n\nhello"}  # fmt: skip
    for name, raw in files.items():
        (tmp_path / name).write_bytes(raw)
    c = warehouse.connect(db)
    warehouse.migrate(c)
    on(c, "sendgrid", **LIVE)
    sent(c, 1)
    c.close()

    def run() -> int:
        return cli.run(["--db", db, "--tenant", "acme", "email-file", *(str(tmp_path / n) for n in files)],
                       transport=Fake(), env=ENV, say=out.append)  # fmt: skip

    assert run() == 0
    text = "\n".join(out)
    assert "bounce.eml: bounce_hard (5.1.1) recorded" in text and "bounce.eml: bounce_soft (4.2.2) recorded" in text
    assert "complaint.eml: complaint (abuse) recorded" in text
    assert "hidden.eml: a complaint (abuse) with the recipient removed by the mailbox provider: not recorded" in text
    assert "notspam.eml: no bounce or complaint in it" in text
    assert "plain.eml: skipped: not a bounce or complaint report" in text
    assert "@" not in text.replace(str(tmp_path), "")
    out.clear()
    assert run() == 0 and "bounce.eml: bounce_hard (5.1.1) was already recorded" in "\n".join(out)
    c = warehouse.connect(db)
    got = {r["reason"]: r for r in c.execute("SELECT * FROM email_suppressions")}
    assert set(got) == {"hard_bounce", "complaint"} and got["hard_bounce"]["source"] == "sendgrid"
    assert '"code":"5.1.1"' in got["hard_bounce"]["metadata"]
    assert health.health(c, "acme")["bounce_soft"] == 0  # john was never emailed, so his event counts for nothing
    c.close()
