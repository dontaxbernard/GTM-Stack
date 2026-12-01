"""Protecting the sending domain after a message leaves: bounces, spam complaints, opt-outs and replies.

Events come from the provider's own suppression lists (`sync`, SendGrid and Mailgun, read-only) or are recorded by a
person (`record`, for Gmail and Outlook, whose bounces arrive as emails in the mailbox). Each event is taken once.

    hard bounce, complaint, opt-out    the address goes on the do-not-email list at once
    3 soft bounces in 30 days          the address goes on the do-not-email list
    hard bounces over 2%, or complaints over 0.1%, of the last 7 days' sends (or, under 50 sends, 5 hard bounces
    or 2 complaints)                   the sender is paused: nothing is sent until a person resumes it

The limits sit at or under what Gmail and Yahoo ask of bulk senders (spam complaints under 0.1%, never 0.3%), so a
problem pauses sending well before the domain's reputation is hurt. Addresses are hashed on arrival.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from gtm_stack import connections as ig
from gtm_stack import email_sending as mail
from gtm_stack.core.client import CallFailed, Client

KINDS = ("bounce_hard", "bounce_soft", "complaint", "unsubscribe", "reply")
SUPPRESS = {"bounce_hard": "bounced", "complaint": "complained", "unsubscribe": "unsubscribed"}
SOFT_BOUNCES, SOFT_DAYS = 3, 30
WINDOW_DAYS, MIN_SENDS = 7, 50
BOUNCE_RATE, COMPLAINT_RATE = 0.02, 0.001
BOUNCE_COUNT, COMPLAINT_COUNT = 5, 2  # the pause rule under MIN_SENDS, where one event swings the rate
DELIVERED = ("sent", "drafted")  # a draft is sent by a person from the mailbox, so its bounces count too
# shortcut: each list is read from the start, up to 10,000 entries a run; page by date (start_time) past that size.
PAGE, MAX_PAGES = 500, 20


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def record(conn: sqlite3.Connection, tenant: str, provider: str, kind: str, *, address: str | None = None,
           digest: str | None = None, event_id: str | None = None, at: datetime | None = None) -> bool:  # fmt: skip
    """Take one event; False when it was already taken. Suppresses the address and pauses the sender as above."""
    if kind not in KINDS:
        raise mail.MailError(f"kind must be one of {', '.join(KINDS)}")
    if address is not None:
        if not mail.ADDRESS.fullmatch(address.strip()):
            raise mail.MailError("not an email address")
        digest = mail.email_hash(address)
    if digest is None:
        raise mail.MailError("an event needs the address or its hash")
    when = _stamp(at or datetime.now(UTC))
    event_id = event_id or f"{kind}:{digest}:{when}"
    with conn:
        try:
            conn.execute("INSERT INTO email_events (tenant, provider, event_id, at, kind, to_sha256) VALUES "
                         "(?, ?, ?, ?, ?, ?)", (tenant, provider, event_id, when, kind, digest))  # fmt: skip
        except sqlite3.IntegrityError:
            return False
        if kind in SUPPRESS:
            mail.suppress_hash(conn, tenant, digest, SUPPRESS[kind])
        elif kind == "bounce_soft":
            since = _stamp(datetime.now(UTC) - timedelta(days=SOFT_DAYS))
            soft = conn.execute("SELECT COUNT(*) AS n FROM email_events WHERE tenant = ? AND to_sha256 = ? AND "
                                "kind = 'bounce_soft' AND at >= ?", (tenant, digest, since)).fetchone()  # fmt: skip
            if soft["n"] >= SOFT_BOUNCES:
                mail.suppress_hash(conn, tenant, digest, "bounced (soft, repeated)")
    check(conn, tenant, provider)
    return True


def health(conn: sqlite3.Connection, tenant: str, provider: str, *, days: int = WINDOW_DAYS,
           since_resume: bool = False) -> dict[str, Any]:  # fmt: skip
    """Sends and events for the last `days` days, with rates as fractions of sends. `since_resume` leaves out the
    events a person already dealt with by resuming the sender."""
    start = _stamp(datetime.now(UTC) - timedelta(days=days))
    sent = conn.execute("SELECT COUNT(*) AS n FROM email_sends WHERE tenant = ? AND provider = ? AND status IN "
                        "(?, ?) AND at >= ?", (tenant, provider, *DELIVERED, start)).fetchone()["n"]  # fmt: skip
    out: dict[str, Any] = {"days": days, "sent": sent}
    for kind in KINDS:
        n = conn.execute("SELECT COUNT(*) AS n FROM email_events WHERE tenant = ? AND provider = ? AND kind = ? "
                         "AND at >= ? AND cleared IN (0, ?)", (tenant, provider, kind, start,
                                                              0 if since_resume else 1)).fetchone()["n"]  # fmt: skip
        out[kind] = n
        out[f"{kind}_rate"] = n / sent if sent else None
    return out


def check(conn: sqlite3.Connection, tenant: str, provider: str) -> str | None:
    """Pause the sender when its last 7 days (since the last resume) cross a limit; the reason, or None."""
    h = health(conn, tenant, provider, since_resume=True)
    if h["sent"] >= MIN_SENDS:
        over = h["bounce_hard"] / h["sent"] > BOUNCE_RATE, h["complaint"] / h["sent"] > COMPLAINT_RATE
    else:
        over = h["bounce_hard"] >= BOUNCE_COUNT, h["complaint"] >= COMPLAINT_COUNT
    if not any(over):
        return None
    reason = (f"{h['bounce_hard']} hard bounces" if over[0] else f"{h['complaint']} spam complaints") + \
        f" in {h['sent']} sends over {WINDOW_DAYS} days; clean the list, then resume"
    with conn:
        if not conn.execute("SELECT 1 FROM email_pauses WHERE tenant = ? AND provider = ?",
                            (tenant, provider)).fetchone():  # fmt: skip
            conn.execute("INSERT INTO email_pauses (tenant, provider, at, reason) VALUES (?, ?, ?, ?)",
                         (tenant, provider, ig._now(), reason))  # fmt: skip
            ig._event(conn, tenant, provider, "email paused", reason)
    return reason


def resume(conn: sqlite3.Connection, tenant: str, provider: str) -> None:
    """A person's yes to send again after fixing the cause. Only events after this count toward the next pause."""
    with conn:
        if not conn.execute("DELETE FROM email_pauses WHERE tenant = ? AND provider = ?", (tenant, provider)).rowcount:
            raise mail.MailError(f"{provider} is not paused")
        conn.execute("UPDATE email_events SET cleared = 1 WHERE tenant = ? AND provider = ?", (tenant, provider))
        ig._event(conn, tenant, provider, "email resumed")


def block_domain(conn: sqlite3.Connection, tenant: str, domain: str, reason: str = "blocked") -> None:
    """Never email anyone at this domain (a customer, partner or competitor). Kept as a hash."""
    domain = domain.strip().lower()
    if not mail.ADDRESS.fullmatch(f"x@{domain}"):
        raise mail.MailError("not a domain, such as acme.com")
    with conn:
        conn.execute("DELETE FROM email_domain_blocks WHERE tenant = ? AND domain_sha256 = ?",
                     (tenant, mail.domain_hash(domain)))  # fmt: skip
        conn.execute("INSERT INTO email_domain_blocks (tenant, domain_sha256, at, reason) VALUES (?, ?, ?, ?)",
                     (tenant, mail.domain_hash(domain), ig._now(), reason[:40]))  # fmt: skip


# --- reading the provider's own suppression lists (read-only) ----------------------------------------------------

SENDGRID = (("bounce_hard", "/v3/suppression/bounces"), ("complaint", "/v3/suppression/spam_reports"),
            ("unsubscribe", "/v3/suppression/unsubscribes"))  # fmt: skip
MAILGUN = (("bounce_hard", "bounces"), ("complaint", "complaints"), ("unsubscribe", "unsubscribes"))


def _sendgrid(c: Client, s: Mapping[str, str]) -> Iterator[tuple[str, str, str]]:
    for kind, path in SENDGRID:
        for page in range(MAX_PAGES):
            rows = c.call("suppressions", "GET", path, params={"limit": str(PAGE), "offset": str(page * PAGE)}).json()
            rows = rows if isinstance(rows, list) else []
            for r in rows:
                if isinstance(r, Mapping) and isinstance(r.get("email"), str):
                    yield kind, r["email"], str(r.get("created", ""))
            if len(rows) < PAGE:
                break


def _mailgun(c: Client, s: Mapping[str, str]) -> Iterator[tuple[str, str, str]]:
    for kind, name in MAILGUN:
        path, params = f"/v3/{s['domain']}/{name}", {"limit": str(PAGE)}
        for _ in range(MAX_PAGES):
            reply = c.call("suppressions", "GET", path, params=params).json()
            items = reply.get("items") if isinstance(reply, Mapping) else None
            items = items if isinstance(items, list) else []
            for r in items:
                if isinstance(r, Mapping) and isinstance(r.get("address"), str):
                    yield kind, r["address"], str(r.get("created_at", ""))
            paging = reply.get("paging") if isinstance(reply, Mapping) else None
            nxt = paging.get("next") if isinstance(paging, Mapping) else None
            if len(items) < PAGE or not isinstance(nxt, str):
                break
            parts = urlsplit(nxt)
            path, params = parts.path, dict(parse_qsl(parts.query))


def _when(created: str) -> datetime | None:
    """A list entry's own time (SendGrid: Unix seconds; Mailgun: an RFC 2822 date), so old entries stay old."""
    try:
        when = datetime.fromtimestamp(int(created), UTC) if created.isdigit() else parsedate_to_datetime(created)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


READERS: dict[str, Callable[[Client, Mapping[str, str]], Iterator[tuple[str, str, str]]]] = {
    "sendgrid": _sendgrid, "mailgun": _mailgun}  # fmt: skip


def sync(conn: sqlite3.Connection, tenant: str, client: Callable[..., Client]) -> dict[str, int]:
    """Read the enabled provider's bounce, complaint and opt-out lists and take each new entry. Counts new events."""
    on = ig.connections(conn, tenant, "email", enabled_only=True)
    if not on:
        raise mail.MailError("no email provider is on")
    c = on[0]
    reader = READERS.get(c.provider.name)
    if reader is None:
        raise mail.MailError(f"{c.provider.name} has no bounce list to read: record bounces with email-event")
    new = dict.fromkeys(SUPPRESS, 0)
    try:
        for kind, address, created in reader(client(c), c.settings):
            if not mail.ADDRESS.fullmatch(address.strip()):
                continue
            digest = mail.email_hash(address)
            if record(conn, tenant, c.provider.name, kind, digest=digest,
                      event_id=f"{c.provider.name}:{kind}:{digest}:{created[:40]}", at=_when(created)):  # fmt: skip
                new[kind] += 1
    except CallFailed as err:
        hint = ": the key needs read access to suppressions" if err.status in (401, 403) else ""
        raise mail.MailError(f"{c.provider.name}: reading suppression lists failed (HTTP {err.status}){hint}") from err
    return new
