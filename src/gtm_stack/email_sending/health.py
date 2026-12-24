"""Protecting the sending domain after a message leaves: bounces, spam complaints, opt-outs and replies.

Events come from the provider's own lists (`sync`: SendGrid and Mailgun, read-only) or are recorded by a person
(`record`: for Gmail and Outlook, whose bounces arrive as emails in the mailbox, and for replies and opt-outs that
reach the business's own inbox). Each event is taken once.

    hard bounce, complaint, opt-out    the address goes on the do-not-email list at once
    3 soft bounces in 30 days          the address goes on the do-not-email list
    pause                              over the last 7 days, at least 2 hard bounces and more than 2% of sends, or at
                                       least 2 complaints and more than 0.1% of sends; under 50 sends the rate is
                                       taken over 50, so one bad day on a small list still pauses

A pause stops sending for the whole business, from every provider, until a person resumes it. Only events for
addresses GTM Stack actually emailed count, each address once. Gmail asks bulk senders to keep spam complaints under
0.1% and never reach 0.3%, so a problem pauses sending well before the domain's reputation is hurt. Complaints count
only when a mailbox provider reports them back, so the true rate is higher than the one shown. Addresses are hashed
on arrival.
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
SUPPRESS = {"bounce_hard": "hard_bounce", "complaint": "complaint", "unsubscribe": "unsubscribe"}
SOFT_BOUNCES, SOFT_DAYS = 3, 30
WINDOW_DAYS, FLOOR, MIN_EVENTS = 7, 50, 2  # the rate is over max(sends, FLOOR); a pause needs MIN_EVENTS addresses
BOUNCE_RATE, COMPLAINT_RATE = 0.02, 0.001
DELIVERED = ("sent", "drafted")  # a draft is sent by a person from the mailbox, so it counts as sent
# shortcut: each list is read from the start every run, up to 500,000 entries, and a longer one is refused; page by date
# once a daily read takes more than a few minutes.
PAGE, MAX_PAGES = 500, 1_000


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def record(conn: sqlite3.Connection, tenant: str, provider: str, kind: str, *, address: str | None = None,
           digest: str | None = None, event_id: str | None = None, at: datetime | None = None,
           cleared: bool = False, code: str = "") -> bool:  # fmt: skip
    """Take one event; False when it was already taken. Suppresses the address and pauses sending as above.
    Without an `event_id`, one event per address, kind and day: recording the same bounce twice counts once.
    `code` is the bounce's status code (such as 5.1.1), kept with the do-not-email entry."""
    if kind not in KINDS:
        raise mail.MailError(f"kind must be one of {', '.join(KINDS)}")
    if address is not None:
        if not mail.ADDRESS.fullmatch(address.strip()):
            raise mail.MailError("not an email address")
        digest = mail.email_hash(address)
    if digest is None:
        raise mail.MailError("an event needs the address or its hash")
    when = _stamp(at or datetime.now(UTC))
    event_id = event_id or f"{kind}:{digest}:{when[:10]}"
    with conn:
        try:
            conn.execute("INSERT INTO email_events (tenant, provider, event_id, at, kind, to_sha256, cleared) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (tenant, provider, event_id, when, kind, digest, int(cleared)))  # fmt: skip
        except sqlite3.IntegrityError:
            return False
        meta = {"event": kind, **({"code": code} if code else {})}
        if kind in SUPPRESS:
            mail.suppress_hash(conn, tenant, digest, SUPPRESS[kind], source=provider, address=address, metadata=meta)
        elif kind == "bounce_soft":
            since = _stamp(datetime.now(UTC) - timedelta(days=SOFT_DAYS))
            soft = conn.execute("SELECT COUNT(*) AS n FROM email_events WHERE tenant = ? AND to_sha256 = ? AND "
                                "kind = 'bounce_soft' AND at >= ?", (tenant, digest, since)).fetchone()  # fmt: skip
            if soft["n"] >= SOFT_BOUNCES:
                mail.suppress_hash(conn, tenant, digest, "soft_bounce", source=provider, address=address,
                                   metadata={**meta, "soft_bounces": soft["n"]})  # fmt: skip
    check(conn, tenant, provider)
    return True


def _resumed(conn: sqlite3.Connection, tenant: str) -> str:
    row = conn.execute("SELECT MAX(at) AS at FROM integration_events WHERE tenant = ? AND event = 'email resumed'",
                       (tenant,)).fetchone()  # fmt: skip
    return str(row["at"] or "")


def health(conn: sqlite3.Connection, tenant: str, *, days: int = WINDOW_DAYS,
           for_pause: bool = False) -> dict[str, Any]:  # fmt: skip
    """The business's sends over the last `days` days, and for each kind the number of addresses it emailed that
    had that event, with its rate as a fraction of sends. `for_pause` leaves out what a person already dealt with
    by resuming (events dated before the resume, or cleared by it) and list entries with no usable time."""
    start = _stamp(datetime.now(UTC) - timedelta(days=days))
    sent = conn.execute("SELECT COUNT(*) AS n FROM email_sends WHERE tenant = ? AND status IN (?, ?) AND at >= ?",
                        (tenant, *DELIVERED, start)).fetchone()["n"]  # fmt: skip
    since = max(start, _resumed(conn, tenant)) if for_pause else start
    out: dict[str, Any] = {"days": days, "sent": sent}
    for kind in KINDS:
        n = conn.execute(
            "SELECT COUNT(DISTINCT e.to_sha256) AS n FROM email_events e WHERE e.tenant = ? AND e.kind = ? "
            "AND e.at >= ? AND e.cleared IN (0, ?) AND EXISTS (SELECT 1 FROM email_sends s WHERE s.tenant = e.tenant "
            "AND s.to_sha256 = e.to_sha256 AND s.status IN (?, ?))",
            (tenant, kind, since, 0 if for_pause else 1, *DELIVERED)).fetchone()["n"]  # fmt: skip
        out[kind] = n
        out[f"{kind}_rate"] = n / sent if sent else None
    return out


def check(conn: sqlite3.Connection, tenant: str, provider: str) -> str | None:
    """Pause sending when the last 7 days (since the last resume) cross a limit; the reason, or None."""
    h = health(conn, tenant, for_pause=True)
    base = max(h["sent"], FLOOR)
    over = [f"{h[k]} {name}" for k, rate, name in (("bounce_hard", BOUNCE_RATE, "hard bounces"),
                                                   ("complaint", COMPLAINT_RATE, "spam complaints"))
            if h[k] >= MIN_EVENTS and h[k] / base > rate]  # fmt: skip
    if not over:
        return None
    reason = f"{' and '.join(over)} in {h['sent']} sends over {WINDOW_DAYS} days; clean the list, then resume"
    with conn:
        if paused(conn, tenant) is None:
            conn.execute("INSERT INTO email_pauses (tenant, provider, at, reason) VALUES (?, ?, ?, ?)",
                         (tenant, provider, ig._now(), reason))  # fmt: skip
            ig._event(conn, tenant, provider, "email paused", reason)
    return reason


def paused(conn: sqlite3.Connection, tenant: str) -> str | None:
    """Why sending is paused for this business, or None."""
    row = conn.execute("SELECT reason FROM email_pauses WHERE tenant = ?", (tenant,)).fetchone()
    return None if row is None else str(row["reason"])


def resume(conn: sqlite3.Connection, tenant: str) -> None:
    """A person's yes to send again after fixing the cause. Only events after this count toward the next pause."""
    with conn:
        row = conn.execute("SELECT provider FROM email_pauses WHERE tenant = ?", (tenant,)).fetchone()
        if row is None:
            raise mail.MailError("sending is not paused")
        conn.execute("DELETE FROM email_pauses WHERE tenant = ?", (tenant,))
        conn.execute("UPDATE email_events SET cleared = 1 WHERE tenant = ?", (tenant,))
        ig._event(conn, tenant, row["provider"], "email resumed")


def block_domain(conn: sqlite3.Connection, tenant: str, domain: str, reason: str = "blocked") -> None:
    """Never email anyone at this domain or its subdomains (a customer, partner or competitor). Kept as a hash."""
    domain = domain.strip().lower()
    if not mail.ADDRESS.fullmatch(f"x@{domain}"):
        raise mail.MailError("not a domain, such as acme.example")
    with conn:
        conn.execute("DELETE FROM email_domain_blocks WHERE tenant = ? AND domain_sha256 = ?",
                     (tenant, mail.domain_hash(domain)))  # fmt: skip
        conn.execute("INSERT INTO email_domain_blocks (tenant, domain_sha256, at, reason) VALUES (?, ?, ?, ?)",
                     (tenant, mail.domain_hash(domain), ig._now(), reason[:40]))  # fmt: skip


# --- reading the provider's own lists (read-only) ------------------------------------------------------------------

LISTS = (("bounce_hard", "bounces"), ("complaint", "complaints"), ("unsubscribe", "unsubscribes"))
SENDGRID_PATHS = {"bounces": "bounces", "complaints": "spam_reports", "unsubscribes": "unsubscribes"}
Entries = Iterator[tuple[str, str, str]]  # (kind, address, its time as the provider gives it)


def _sendgrid(c: Client, s: Mapping[str, str], cut: list[str]) -> Entries:
    for kind, op in LISTS:
        for page in range(MAX_PAGES):
            rows = c.call(op, "GET", f"/v3/suppression/{SENDGRID_PATHS[op]}",
                          params={"limit": str(PAGE), "offset": str(page * PAGE)}).json()  # fmt: skip
            rows = rows if isinstance(rows, list) else []
            for r in rows:
                if isinstance(r, Mapping) and isinstance(r.get("email"), str):
                    yield kind, r["email"], str(r.get("created", ""))
            if len(rows) < PAGE:
                break
        else:
            cut.append(op)


def _mailgun(c: Client, s: Mapping[str, str], cut: list[str]) -> Entries:
    for kind, op in LISTS:
        path, params = f"/v3/{s['domain']}/{op}", {"limit": str(PAGE)}
        for _ in range(MAX_PAGES):
            reply = c.call(op, "GET", path, params=params).json()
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
            if parts.path != path:  # the next page must be the same list; the guard checks the host
                raise mail.MailError(f"mailgun: the next page of {op} points somewhere else")
            params = dict(parse_qsl(parts.query))
        else:
            cut.append(op)


def _when(created: str) -> datetime | None:
    """A list entry's own time (SendGrid: Unix seconds; Mailgun: an RFC 2822 date), so old entries stay old."""
    try:
        when = datetime.fromtimestamp(int(created), UTC) if created.isdigit() else parsedate_to_datetime(created)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


READERS: dict[str, Callable[[Client, Mapping[str, str], list[str]], Entries]] = {
    "sendgrid": _sendgrid, "mailgun": _mailgun}  # fmt: skip


def sync(conn: sqlite3.Connection, tenant: str, client: Callable[..., Client]) -> dict[str, int]:
    """Read the enabled provider's bounce, complaint and opt-out lists and take each new entry. Returns the new events
    per kind. An entry with no usable time is suppressed but
    never counts toward a pause. A finished read is logged as `email synced`, which live sending needs. When a list is
    too long to read, what was read is taken and live sending stops at once: people past its end asked to stop too."""
    on = ig.connections(conn, tenant, "email", enabled_only=True)
    if not on:
        raise mail.MailError("no email provider is on")
    c = on[0]
    reader = READERS.get(c.provider.name)
    if reader is None:
        raise mail.MailError(f"{c.provider.name} has no bounce list to read: record bounces with email-event")
    new, cut = dict.fromkeys(SUPPRESS, 0), list[str]()
    try:
        for kind, address, created in reader(client(c), c.settings, cut):
            if not mail.ADDRESS.fullmatch(address.strip()):
                continue
            digest, at = mail.email_hash(address), _when(created)
            if record(conn, tenant, c.provider.name, kind, digest=digest, at=at, cleared=at is None,
                      event_id=f"{c.provider.name}:{kind}:{digest}:{created[:40]}"):  # fmt: skip
                new[kind] += 1
    except CallFailed as err:
        hint = ": the key needs read access to suppressions" if err.status in (401, 403) else ""
        raise mail.MailError(f"{c.provider.name}: reading suppression lists failed (HTTP {err.status}){hint}") from err
    finally:
        if cut:  # whatever else went wrong after it
            with conn:
                ig._event(conn, tenant, c.provider.name, mail.CUT_SHORT, ", ".join(cut))
    if cut:
        raise mail.MailError(f"the {' and '.join(cut)} list has over {PAGE * MAX_PAGES:,} entries and was not "
                             "read to its end, so live sending is off until it is: send this message to whoever "
                             "set up GTM Stack for you")  # fmt: skip
    with conn:
        ig._event(conn, tenant, c.provider.name, mail.SYNCED, ", ".join(f"{n} new {k}" for k, n in new.items()))
    return new
