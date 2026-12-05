"""Reading bounce and spam-complaint reports saved from the sending mailbox (.eml files), so Gmail and Outlook
senders don't have to type each one in.

    bounce      a delivery status notification (RFC 3464: multipart/report; report-type=delivery-status). Each
                failed recipient is a hard or soft bounce, by its status code:
                    hard    5.0.x, 5.1.x (no such mailbox or domain), 5.2.1 (mailbox disabled), 5.4.4 (no route
                            to the domain): the address itself is bad
                    soft    every 4.x.x, and every other 5.x.x (mailbox full, message too big, blocked by policy or
                            reputation): the address may work later, so it is suppressed only after 3 in 30 days
                A "delayed" notice is not a bounce and is skipped, as are delivered and relayed recipients.
    complaint   a feedback report (ARF, RFC 5965: multipart/report; report-type=feedback-report) of type abuse,
                fraud, virus, other or one not known; "not-spam" and "auth-failure" are skipped. Many mailbox
                providers remove the recipient from the report: then the complaint can't be matched to an address
                and is returned with no address, for a person to count.

Addresses are returned for the one call that records them (`health.record` hashes them) and never logged.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from email import policy
from email.message import Message
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime

from gtm_stack import email_sending as mail

MAX_BYTES = 10_000_000
STATUS = re.compile(r"\b([245])\.(\d{1,3})\.(\d{1,3})\b")
BASIC = re.compile(r"\b([245])\d\d\b")
HARD = (("0", None), ("1", None), ("2", "1"), ("4", "4"))  # (subject, detail); None is any detail
SKIP_FEEDBACK = ("not-spam", "auth-failure")


class FeedbackError(mail.MailError):
    """The file is not a bounce or complaint report GTM Stack can read. The reason never holds an address."""


@dataclass(frozen=True)
class Feedback:
    kind: str  # bounce_hard | bounce_soft | complaint
    address: str | None  # None when the report hides the recipient
    code: str  # the status code (5.1.1), or the complaint's feedback type (abuse)
    event_id: str
    at: datetime | None


def classify(status: str) -> str | None:
    """bounce_hard, bounce_soft, or None for a status that is not a failure (2.x.x) or can't be read."""
    m = STATUS.fullmatch(status.strip())
    if m is None:
        return None
    klass, subject, detail = m.groups()
    if klass == "2":
        return None
    if klass == "4":
        return "bounce_soft"
    return "bounce_hard" if any(s == subject and d in (None, detail) for s, d in HARD) else "bounce_soft"


def _status(block: Message) -> str:
    """The recipient's status code: the Status field, else one in the diagnostic text, else the basic SMTP code."""
    status = str(block.get("Status", "")).strip()
    if STATUS.fullmatch(status):
        return status
    diag = str(block.get("Diagnostic-Code", ""))
    m = STATUS.search(diag)
    if m:
        return m.group(0)
    basic = BASIC.search(diag)
    return f"{basic.group(1)}.0.0" if basic else ""


def _address(value: str) -> str | None:
    """The address in a field like "rfc822; jane@acme.example" or "Jane <jane@acme.example>"; None if not one."""
    value = re.sub(r"(?i)^\s*rfc822\s*;", "", value)
    for _, addr in getaddresses([value]):
        if mail.ADDRESS.fullmatch(addr.strip()):
            return addr.strip()
    return None


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        at = parsedate_to_datetime(str(value))
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo is not None else None


def _blocks(part: Message) -> list[Message]:
    payload = part.get_payload()
    return [b for b in payload if isinstance(b, Message)] if isinstance(payload, list) else []


def read(raw: bytes) -> list[Feedback]:
    """Every bounce or complaint in one saved report; an empty list when it holds none (a delay, a not-spam)."""
    if len(raw) > MAX_BYTES:
        raise FeedbackError("the file is over 10 MB: not a bounce or complaint report")
    msg = BytesParser(policy=policy.compat32).parsebytes(raw)
    ident = hashlib.sha256(str(msg.get("Message-ID") or "").encode() or raw).hexdigest()[:32]
    parts = {p.get_content_type(): p for p in msg.walk()}
    if msg.get_content_type() != "multipart/report":
        raise FeedbackError("not a bounce or complaint report (it is not multipart/report)")
    if "message/feedback-report" in parts:
        return _complaint(parts, ident, _when(msg.get("Date")))
    if "message/delivery-status" in parts:
        return _bounces(parts["message/delivery-status"], ident, _when(msg.get("Date")))
    raise FeedbackError("not a bounce or complaint report (no delivery-status or feedback-report part)")


def _complaint(parts: dict[str, Message], ident: str, sent: datetime | None) -> list[Feedback]:
    fields = _blocks(parts["message/feedback-report"])
    report = fields[0] if fields else Message()
    kind = str(report.get("Feedback-Type", "")).strip().lower()
    if not kind:
        raise FeedbackError("the feedback report has no Feedback-Type")
    if kind in SKIP_FEEDBACK:
        return []
    address = _address(str(report.get("Original-Rcpt-To", "")))
    original = parts.get("message/rfc822") or parts.get("text/rfc822-headers")
    if address is None and original is not None:
        inner = _blocks(original)
        body = original.get_payload(decode=True)
        head = inner[0] if inner else BytesParser(policy=policy.compat32).parsebytes(
            body if isinstance(body, bytes) else b"", headersonly=True)  # fmt: skip
        address = _address(str(head.get("To", "")))
    at = _when(report.get("Arrival-Date") or report.get("Received-Date")) or sent
    return [Feedback("complaint", address, kind[:40], f"arf:{ident}", at)]


def _bounces(part: Message, ident: str, sent: datetime | None) -> list[Feedback]:
    recipients = [b for b in _blocks(part) if b.get("Action") or b.get("Final-Recipient")]
    if not recipients:
        raise FeedbackError("the delivery status has no recipient")
    out = []
    for n, block in enumerate(recipients):
        if str(block.get("Action", "")).strip().lower() != "failed":
            continue
        status = _status(block)
        kind = classify(status)
        if kind is None:
            continue
        address = _address(str(block.get("Final-Recipient") or block.get("Original-Recipient") or ""))
        out.append(Feedback(kind, address, status, f"dsn:{ident}:{n}", _when(block.get("Last-Attempt-Date")) or sent))
    return out
