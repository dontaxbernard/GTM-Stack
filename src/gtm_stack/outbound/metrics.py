"""Totals to date for each version of a test, one campaign per channel: counts of people, never who they are.

A campaign is `<test>:<channel>`, such as `opener:email`. Every count is of people first contacted on that channel, by
the version they were contacted with, and a person counts once in each. Nothing here compares the versions.

A count is left out, never given as 0, while nobody has looked for it:

    contacted           always there; on LinkedIn the same number is connection_requests_sent
    calls, connects     phone only: every call recorded, and the people who picked up
    bounces             email only: SendGrid's and Mailgun's lists read, or the mailbox marked `bounces-checked`
    replies, meetings   the mailbox marked `replies-checked`, or LinkedIn marked `checked`; phone has meetings only
    connection_requests_accepted    LinkedIn marked `checked`
    positive_replies    the same, and every reply marked interested or not
    unsubscribes        the opt-out mailbox marked `opt-outs-checked` (and those lists read), or LinkedIn `checked`

"Looked" means after the last message on that channel went out, and in the last 7 days. Delivery is never given: no
provider reports it to GTM Stack.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from gtm_stack import email_sending as mail
from gtm_stack.core import days
from gtm_stack.email_sending.suppression import stamp
from gtm_stack.outbound import by_hand
from gtm_stack.outbound.own_copy import VERSIONS

CHANNELS = ("email", "linkedin", "phone")
FIELDS = {
    "email": ("contacted", "bounces", "replies", "positive_replies", "meetings", "unsubscribes"),
    "linkedin": ("contacted", "connection_requests_sent", "connection_requests_accepted", "replies",
                 "positive_replies", "meetings", "unsubscribes"),
    "phone": ("contacted", "calls", "connects", "meetings", "unsubscribes"),
}  # fmt: skip
FRESH = timedelta(days=7)
People = dict[str, dict[str, str]]  # version -> person -> when first contacted


class NoCampaign(LookupError):
    """No such campaign; the message lists the ones there are."""


def _contacted(conn: sqlite3.Connection, tenant: str) -> dict[str, People]:
    """Everyone contacted in a test, by campaign."""
    out: dict[str, People] = {}

    def add(test: str, channel: str, version: str, person: str, at: str) -> None:
        people = out.setdefault(f"{test}:{channel}", {v: {} for v in VERSIONS})[version]
        people[person] = min(at, people.get(person, at))

    for r in conn.execute("SELECT to_sha256, started_at, lead FROM email_sequences WHERE tenant = ?", (tenant,)):
        lead = json.loads(r["lead"])
        if lead.get("test"):
            add(lead["test"].replace(" ", "-"), "email", lead["version"], r["to_sha256"], r["started_at"])
    for r in conn.execute("SELECT * FROM outreach_log WHERE tenant = ? AND test IS NOT NULL AND ((channel = 'linkedin' "
                          "AND event = 'sent') OR (channel = 'phone' AND event IN ('no_answer', 'replied')))",
                          (tenant,)):  # fmt: skip
        add(r["test"], r["channel"], r["version"], r["to_sha256"], r["at"])
    return out


def campaigns(conn: sqlite3.Connection, tenant: str) -> list[str]:
    return sorted(_contacted(conn, tenant))


def _events(conn: sqlite3.Connection, tenant: str, channel: str) -> dict[str, dict[str, str]]:
    """Event -> person -> the latest time it was recorded, on one channel."""
    out: dict[str, dict[str, str]] = {}
    found = [(r["event"], r["to_sha256"], r["at"]) for r in conn.execute(
        "SELECT event, to_sha256, at FROM outreach_log WHERE tenant = ? AND channel = ?",
        (tenant, channel))]  # fmt: skip
    if channel == "email":
        names = {"reply": "replied", "unsubscribe": "stop", "bounce_hard": "bounce", "bounce_soft": "bounce"}
        found += [(names.get(r["kind"], r["kind"]), r["to_sha256"], r["at"]) for r in conn.execute(
            "SELECT kind, to_sha256, at FROM email_events WHERE tenant = ?", (tenant,))]  # fmt: skip
    for event, person, at in found:
        people = out.setdefault(event, {})
        people[person] = max(at, people.get(person, at))
    return out


def _day(at: str) -> str:
    return days.local_day(datetime.fromisoformat(at))


def _looked(conn: sqlite3.Connection, tenant: str, channel: str, everyone: Iterable[str], now: datetime) -> set[str]:
    """Which of bounces, replies and unsubscribes somebody looked for."""
    people = set(everyone)
    if channel == "linkedin":
        need = {"replies": [("linkedin", mail.REPLIES_CHECKED)], "unsubscribes": [("linkedin", mail.REPLIES_CHECKED)]}
        last = max((r["logged_at"] for r in conn.execute("SELECT to_sha256, logged_at FROM outreach_log WHERE "
                    "tenant = ? AND channel = 'linkedin' AND event IN ('sent', 'messaged', 'messaged_again')",
                    (tenant,))
                    if r["to_sha256"] in people), default="")  # fmt: skip
    else:
        sends = [r for r in conn.execute("SELECT to_sha256, provider, at FROM email_sends WHERE tenant = ? AND "
                                         "status = 'sent'", (tenant,)) if r["to_sha256"] in people]  # fmt: skip
        by = sorted({r["provider"] for r in sends})
        last = max((r["at"] for r in sends), default="")
        synced = [(p, mail.SYNCED) for p in by if p in mail.LISTS]
        need = {
            "bounces": synced + [(p, mail.BOUNCES_CHECKED) for p in by if p not in mail.LISTS],
            "replies": [(p, mail.REPLIES_CHECKED) for p in by],
            "unsubscribes": synced + [(p, mail.OPT_OUTS_CHECKED) for p in by],
        }
    enough = max(last, stamp(now - FRESH))
    return {what for what, marks in need.items()
            if all(by_hand.last_mark(conn, tenant, p, event) >= enough for p, event in marks)}  # fmt: skip


def totals(conn: sqlite3.Connection, tenant: str, ref: str, now: datetime) -> dict[str, Any]:
    """`{"campaign_ref": ..., "arms": [{"arm_ref": "A", "contacted": 25, ...}, ...]}`."""
    every = _contacted(conn, tenant)
    if ref not in every:
        raise NoCampaign(f"no campaign {ref!r}; there is {', '.join(sorted(every)) or 'none yet'}")
    arms, channel = every[ref], ref.rpartition(":")[2]
    events = _events(conn, tenant, channel)
    everyone = {p for people in arms.values() for p in people}
    looked = _looked(conn, tenant, channel, everyone, now) if channel != "phone" else set()

    def those(people: Mapping[str, str], event: str) -> set[str]:
        # By day: an event may be recorded for a day, with no time.
        return {p for p, at in events.get(event, {}).items() if p in people and _day(at) >= _day(people[p])}

    unmarked = any(those(people, "replied") - those(people, "interested") - those(people, "not_interested")
                   - those(people, "stop") for people in arms.values())  # fmt: skip
    out = []
    for version, people in arms.items():
        arm: dict[str, Any] = {"arm_ref": version, "contacted": len(people)}
        if channel == "phone":  # each call is recorded as it is made, so nothing is left to look for
            missed = sum(len(by_hand.calls(conn, tenant, p)) for p in people)
            picked_up = those(people, "replied")
            out.append(arm | {"calls": missed + len(picked_up), "connects": len(picked_up),
                              "meetings": len(those(people, "meeting") & picked_up),
                              "unsubscribes": len(those(people, "stop"))})  # fmt: skip
            continue
        if channel == "linkedin":
            arm["connection_requests_sent"] = len(people)
            if "replies" in looked:
                arm["connection_requests_accepted"] = len(those(people, "accepted"))
        if "bounces" in looked:
            arm["bounces"] = len(those(people, "bounce"))
        if "replies" in looked:
            arm["replies"] = len(those(people, "replied"))
            if not unmarked:
                arm["positive_replies"] = len(those(people, "interested") & those(people, "replied"))
            arm["meetings"] = len(those(people, "meeting") & those(people, "replied"))
        if "unsubscribes" in looked:
            arm["unsubscribes"] = len(those(people, "stop"))
        out.append(arm)
    return {"campaign_ref": ref, "arms": out}
