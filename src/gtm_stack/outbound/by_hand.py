"""What a person does by hand on LinkedIn or the phone, and how people answer on any channel.

GTM Stack never touches LinkedIn and never dials: a person does each step from the daily list (`make by-hand`), then
records it here.

    linkedin    sent, accepted, messaged, messaged-again, replied, interested, not-interested, meeting, stop
    phone       no-answer, replied (they talked), interested, not-interested, meeting, stop
    email       replied, interested, not-interested, meeting, stop

A meeting is recorded as interested too, and both as a reply; it belongs to the one channel it came from. A reply on
LinkedIn is recorded as accepted too, and a stop on the phone as a call they answered. The last of interested and
not-interested stands. Any answer on any channel ends the person's emails (`email_sending` checks it before every
message), and a stop puts them on the do-not-email list for good and takes them off every list here. It also holds for
their phone number and LinkedIn page, under any address (`know`). Each day an answer was given is kept for the
monthly results (`outreach_answers`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gtm_stack import connections as ig
from gtm_stack import crm
from gtm_stack import email_sending as mail
from gtm_stack.crm import csv_send, person_ids
from gtm_stack.email_sending import health
from gtm_stack.email_sending import suppression as sup
from gtm_stack.outbound import names as people
from gtm_stack.outbound import sequences

ANSWERS = ("replied", "interested", "not_interested", "meeting", "stop")
EVENTS = {"linkedin": ("sent", "accepted", "messaged", "messaged_again", *ANSWERS),
          "phone": ("no_answer", *ANSWERS), "email": ANSWERS}  # fmt: skip
IMPLIES = {"interested": ("replied",), "not_interested": ("replied",), "meeting": ("replied", "interested")}
OPPOSITE = {"interested": "not_interested", "meeting": "not_interested", "not_interested": "interested"}
# What must be undone first: an event is never left resting on one that is gone.
NEEDED_BY = {"sent": ("accepted", *ANSWERS[:-1]), "accepted": ("messaged", "replied"),
             "messaged": ("messaged_again",), "replied": ANSWERS[1:-1],
             "interested": ("meeting",)}  # fmt: skip
NO_ARM = sequences.Arm(None, None)
QUIET = timedelta(days=2)  # after the first message, LinkedIn is left alone this long
MAX_CALLS = 3  # unanswered calls to one person before they leave the list


class NotLogged(ValueError):
    """An event was refused; the message says what to do, never the address."""


def know(conn: sqlite3.Connection, tenant: str, folder: Path, contacts: Iterable[Mapping[str, Any]],
         numbers: tuple[str, ...] = ()) -> None:  # fmt: skip
    """Remember, as hashes, the phone numbers and LinkedIn pages of the last import's `contacts`, so a stop holds for
    all three. A page with another listed person's name is left out: its column probably slid."""
    imported = {c["email_hash"] for c in contacts}  # not everyone in the files: an erased person's row may still be
    named = people.Names(csv_send.names(folder))
    with conn:
        for address, found in csv_send.ids(folder, numbers).items():
            person = str(crm.hashed_email(address))
            if person not in imported:
                continue
            for kind, key in found:
                if kind == "phone" or named.page(person, key)[0] is None:
                    conn.execute("INSERT INTO person_ids (tenant, to_sha256, list_sha256, kind, id_sha256) "
                                 "VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                                 (tenant, person, sup.email_digest(address), kind, person_ids.digest((kind, key))))


def known(conn: sqlite3.Connection, tenant: str, address: str) -> list[str]:
    """Which kinds of id are remembered for this address."""
    return [r[0] for r in conn.execute("SELECT DISTINCT kind FROM person_ids WHERE tenant = ? AND to_sha256 = ? "
                                       "ORDER BY kind DESC", (tenant, mail.email_hash(address)))]  # fmt: skip


def rows(conn: sqlite3.Connection, tenant: str, person: str, channel: str) -> dict[str, dict[str, Any]]:
    """What is recorded for one person on one channel, by event (the latest day of a no_answer)."""
    return {r["event"]: dict(r) for r in conn.execute(
        "SELECT * FROM outreach_log WHERE tenant = ? AND to_sha256 = ? AND channel = ? ORDER BY day",
        (tenant, person, channel))}  # fmt: skip


def calls(conn: sqlite3.Connection, tenant: str, person: str) -> list[str]:
    """The days this person was called and didn't answer."""
    return [r["day"] for r in conn.execute("SELECT day FROM outreach_log WHERE tenant = ? AND to_sha256 = ? AND "
                                           "event = 'no_answer' ORDER BY day", (tenant, person))]  # fmt: skip


def noted_at(conn: sqlite3.Connection, tenant: str, person: str) -> datetime | None:
    """When this person's LinkedIn note was sent, as recorded."""
    sent = rows(conn, tenant, person, "linkedin").get("sent")
    return datetime.fromisoformat(sent["at"]) if sent else None


def quiet(have: Mapping[str, Mapping[str, Any]], now: datetime) -> bool:
    """Whether two days have not passed since the first LinkedIn message. One recorded for a day may have gone out at
    the end of it."""
    first = have["messaged"]
    whole_day = timedelta(days=first["at"] != first["logged_at"])
    return now < datetime.fromisoformat(first["at"]) + whole_day + QUIET


def answer_yourself(conn: sqlite3.Connection, tenant: str, address: str) -> bool:
    """Whether they replied on LinkedIn, nobody has recorded yet what came of it, and they may still be written to."""
    have = rows(conn, tenant, mail.email_hash(address), "linkedin")
    return ("replied" in have and not have.keys() & {"interested", "not_interested"}
            and stopped(conn, tenant, address) is None)  # fmt: skip


def sent_since(conn: sqlite3.Connection, tenant: str, since: datetime) -> int:
    """Notes that may have gone out since then: one recorded for a day may have gone out at the end of it."""
    return int(conn.execute("SELECT COUNT(*) FROM outreach_log WHERE tenant = ? AND channel = 'linkedin' AND "
                            "event = 'sent' AND (at >= ? OR (at != logged_at AND at >= ?))",
                            (tenant, sup.stamp(since),
                             sup.stamp(since - timedelta(days=1)))).fetchone()[0])  # fmt: skip


def closed(conn: sqlite3.Connection, tenant: str, address: str) -> str | None:
    """Why this person may not be contacted by hand, or None. A bounced email address doesn't stop a LinkedIn note."""
    person = mail.email_hash(address)
    # Before the list below: every stop is on it too, and an answer is the clearer reason.
    if mail.answered_by_hand(conn, tenant, address) or conn.execute(
            "SELECT 1 FROM email_events WHERE tenant = ? AND to_sha256 = ? AND kind = 'reply'",
            (tenant, person)).fetchone():  # fmt: skip
        return "they already answered"
    return stopped(conn, tenant, address)


def stopped(conn: sqlite3.Connection, tenant: str, address: str) -> str | None:
    """Why nothing more may be sent to this person on any channel, or None."""
    for digest in sup.match_digests(address):
        if conn.execute("SELECT 1 FROM email_suppressions WHERE tenant = ? AND email_sha256 = ? AND scope = 'global' "
                        "AND reason IN ('unsubscribe', 'complaint', 'manual')",
                        (tenant, digest)).fetchone():  # fmt: skip
            return "they asked to stop, or are on the do-not-email list"
    if mail.same_person_stopped(conn, tenant, address):
        return mail.SAME_PERSON
    return "their company's domain is blocked" if mail.domain_blocked(conn, tenant, address) else None


def show(conn: sqlite3.Connection, tenant: str, person: str, channel: str, test: str | None, version: str | None,
         at: datetime) -> None:  # fmt: skip
    """Remember that this person's text was put on screen, and for which version."""
    with conn:
        conn.execute("DELETE FROM outreach_log WHERE tenant = ? AND to_sha256 = ? AND channel = ? AND event = 'shown'",
                     (tenant, person, channel))  # fmt: skip
        _insert(conn, tenant, person, channel, "shown", at, sequences.Arm(test, version))


def local_day(at: datetime) -> str:
    """The date where GTM Stack runs: a call at 5 PM in California belongs to that day, not to UTC's next one."""
    return at.astimezone().strftime("%Y-%m-%d")


def _insert(conn: sqlite3.Connection, tenant: str, person: str, channel: str, event: str, at: datetime,
            arm: sequences.Arm) -> bool:  # fmt: skip
    return conn.execute("INSERT INTO outreach_log (tenant, to_sha256, channel, event, day, at, logged_at, test, "
                        "version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                        (tenant, person, channel, event, local_day(at) if event == "no_answer" else "", sup.stamp(at),
                         sup.stamp(datetime.now(UTC)), arm.test, arm.version)).rowcount > 0  # fmt: skip


def _keep_answer(conn: sqlite3.Connection, tenant: str, person: str, channel: str, event: str, at: datetime) -> bool:
    """Keep the day of every answer, for the monthly results: the log holds only the first of each."""
    return event != "replied" and conn.execute(
        "INSERT INTO outreach_answers (tenant, to_sha256, channel, event, at) VALUES (?, ?, ?, ?, ?) ON CONFLICT DO "
        "NOTHING", (tenant, person, channel, event, sup.stamp(at))).rowcount > 0  # fmt: skip


def _first_email(conn: sqlite3.Connection, tenant: str, person: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT at, provider FROM email_sends WHERE tenant = ? AND to_sha256 = ? AND status IN "
                       "(?, ?, ?, ?) AND message_id NOT LIKE 'email-test.%' ORDER BY at",
                       (tenant, person, *mail.SPENT)).fetchone()  # fmt: skip
    return dict(row) if row else None


def record(conn: sqlite3.Connection, tenant: str, channel: str, event: str, address: str, at: datetime) -> str:
    """Take one event, and say so. What people did is never refused: an answer from anyone GTM Stack listed or emailed
    ends their emails, even when it can't be counted for a version, and a stop is taken for any address. Refused: an
    address nobody contacted (a typing mistake), and a day before the first contact."""
    if event not in EVENTS[channel]:
        raise NotLogged(f"{channel} takes {', '.join(EVENTS[channel])}".replace("_", "-"))
    if not mail.ADDRESS.fullmatch(address.strip()):
        raise NotLogged("not an email address")
    person = mail.email_hash(address)
    if event == "stop":
        return _said(_stop(conn, tenant, channel, address, at))
    have, email = rows(conn, tenant, person, channel), _first_email(conn, tenant, person)
    if email is None and not any(rows(conn, tenant, person, c) for c in EVENTS):
        raise NotLogged("this address was never on your list or emailed: use the address the list shows")
    if event == "accepted" and "sent" not in have:
        raise NotLogged("no LinkedIn note to this address is recorded: record it as sent first (add --on for the day "
                        "it went out)")  # fmt: skip
    if event == "messaged" and "accepted" not in have:
        raise NotLogged("they have not accepted yet, as far as the log says: record accepted first")
    if event == "messaged_again" and "messaged" not in have:
        raise NotLogged("no first message is recorded: record it as messaged first")
    first = email if channel == "email" else have.get("sent")
    if first and local_day(at) < local_day(datetime.fromisoformat(first["at"])):
        raise NotLogged("that day is before the first contact")
    if "meeting" in have and event == "not_interested":
        raise NotLogged("they have a meeting recorded: undo it first if that was a mistake")
    if event == "meeting" and (other := conn.execute(
            "SELECT channel FROM outreach_log WHERE tenant = ? AND to_sha256 = ? AND event = 'meeting' "
            "AND channel != ?", (tenant, person, channel)).fetchone()):  # fmt: skip
        raise NotLogged(f"their meeting is already recorded on {other['channel']}, and it counts once: "
                        "undo it there first")  # fmt: skip
    arm, uncounted = _arm(conn, tenant, person, channel, event, have, email is not None, at)
    also = {"linkedin": ("accepted",) if "sent" in have else ()}.get(channel, ()) if event in ANSWERS else ()
    with conn:
        if event in OPPOSITE:
            conn.execute("DELETE FROM outreach_log WHERE tenant = ? AND to_sha256 = ? AND channel = ? AND event = ?",
                         (tenant, person, channel, OPPOSITE[event]))  # fmt: skip
        for implied in (*also, *IMPLIES.get(event, ())):
            _insert(conn, tenant, person, channel, implied, at, arm)
        new = _insert(conn, tenant, person, channel, event, at, arm)
        again = event in ANSWERS and _keep_answer(conn, tenant, person, channel, event, at)
    if channel == "email" and email:  # where follow-ups and the sending health look for it
        health.record(conn, tenant, email["provider"], "reply", address=address, at=at)
    return _said(new, again) + (f", but not counted for a version: {uncounted}" if uncounted else "")


def _said(new: bool, again: bool = False) -> str:
    return "recorded" if new else "was already recorded" + (", and this day is kept too" if again else "")


def _arm(conn: sqlite3.Connection, tenant: str, person: str, channel: str, event: str, have: dict[str, dict[str, Any]],
         emailed: bool, at: datetime) -> tuple[sequences.Arm, str]:  # fmt: skip
    """The version an event is counted for, or none and why. A first contact keeps its version from here on."""
    if channel == "email":  # its version is with the emails it answers
        return NO_ARM, "" if emailed else "no email went to this address"
    first = channel == "phone" or event == "sent"
    start = have.get("shown" if first else "sent")
    if start is None:
        return NO_ARM, f"no {'list showed their call' if channel == 'phone' else 'LinkedIn note is recorded as sent'}"
    arm = sequences.Arm(start["test"], start["version"])
    if first and not sequences.keep_version(conn, tenant, person, arm, at):
        return NO_ARM, sequences.VERSION_CHANGED
    return arm, ""


def _stop(conn: sqlite3.Connection, tenant: str, channel: str, address: str, at: datetime) -> bool:
    person = mail.email_hash(address)
    mail.suppress(conn, tenant, address, source=channel)  # first: whatever happens next, nothing more goes out
    if channel == "email":
        sent = _first_email(conn, tenant, person)
        health.record(conn, tenant, sent["provider"] if sent else "email", "unsubscribe", address=address, at=at)
    have = rows(conn, tenant, person, channel)
    start = have.get("sent") or have.get("shown")
    arm = sequences.Arm(start["test"], start["version"]) if start else NO_ARM
    with conn:
        if channel == "phone" and start:  # they talked: leaving it out would flatter the calls that worked
            _insert(conn, tenant, person, channel, "replied", at, arm)
        _keep_answer(conn, tenant, person, channel, "stop", at)
        return _insert(conn, tenant, person, channel, "stop", at, arm)


def undo(conn: sqlite3.Connection, tenant: str, channel: str, event: str, address: str) -> None:
    """Take back one event recorded by mistake, on every day it was recorded for. A stop is never taken back, and a
    kept version stays kept."""
    if event == "stop":
        raise NotLogged("a stop is never undone")
    person = mail.email_hash(address)
    have = rows(conn, tenant, person, channel)
    if event not in have:
        raise NotLogged(f"no {event} is recorded for this address on {channel}".replace("_", "-"))
    if later := [e for e in NEEDED_BY.get(event, ()) if e in have]:
        raise NotLogged(f"undo {later[-1]} first".replace("_", "-"))
    with conn:
        conn.execute("DELETE FROM outreach_log WHERE tenant = ? AND to_sha256 = ? AND channel = ? AND event = ? AND "
                     "day = ?", (tenant, person, channel, event, have[event]["day"]))  # fmt: skip
        conn.execute("DELETE FROM outreach_answers WHERE tenant = ? AND to_sha256 = ? AND channel = ? AND event = ?",
                     (tenant, person, channel, event))  # fmt: skip
        if (channel, event) == ("email", "replied"):
            conn.execute("DELETE FROM email_events WHERE tenant = ? AND to_sha256 = ? AND kind = 'reply'",
                         (tenant, person))  # fmt: skip


def mark_checked(conn: sqlite3.Connection, tenant: str) -> None:
    """A person read their LinkedIn messages and recorded every answer."""
    with conn:
        ig.log_event(conn, tenant, "linkedin", mail.REPLIES_CHECKED)


def must_check(conn: sqlite3.Connection, tenant: str, people: Iterable[str], now: datetime) -> bool:
    """Whether anyone here got a LinkedIn note and nobody has looked for LinkedIn answers in the last 24 hours."""
    noted = any("sent" in rows(conn, tenant, p, "linkedin") for p in people)
    since = now - timedelta(hours=24)
    return noted and last_mark(conn, tenant, "linkedin", mail.REPLIES_CHECKED) < sup.stamp(since)


def last_mark(conn: sqlite3.Connection, tenant: str, provider: str, event: str) -> str:
    """When a person (or a sync) last marked this checked, or empty."""
    return str(conn.execute("SELECT MAX(at) FROM integration_events WHERE tenant = ? AND provider = ? AND event = ?",
                            (tenant, provider, event)).fetchone()[0] or "")  # fmt: skip
