"""Bring-your-own calendar: real free/busy and booked holds on the reps' own Google or Outlook calendars.

The business connects its own OAuth app (client id and secret) and a refresh token from one consent, and maps each
rep id to that rep's calendar (`reps`: "sdr-01=ana@acme.example,sdr-02=..."). Free slots are 30 minutes long, on
weekdays, inside the business's working hours in its own time zone, and clear of every busy block.

Reading free/busy changes nothing. A hold is an event on the rep's calendar: a write, so it waits for a person's yes
like every other write, and it is sent with an id derived from the lead and slot so a retry never books twice. The
prospect is not invited and no prospect email is sent anywhere: the hold says only which inbound submission it is.

`CalendarTransport` answers inbound's calendar calls (free slots and holds) from the connected calendar, so inbound
runs unchanged once a run is pointed at it.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client, Monitor, Request, Response, Transport

SLOT = timedelta(minutes=30)
MAX_WINDOW = timedelta(days=14)
MAX_REPS = 200
TRIAL = "calendar-test-"  # submission ids of `trial_hold`, which never come from inbound


class CalendarError(ig.IntegrationError):
    """The calendar could not answer (the provider refused, failed or sent something unreadable)."""


# --- settings ---------------------------------------------------------------------------------------------------


def reps(settings: Mapping[str, str]) -> dict[str, str]:
    """rep id -> calendar id, from "sdr-01=ana@acme.example,sdr-02=ben@acme.example"."""
    out: dict[str, str] = {}
    for pair in settings.get("reps", "").split(","):
        rep, sep, cal = (part.strip() for part in pair.partition("="))
        if not sep or not ig.NAME.fullmatch(rep) or not cal or len(cal) > 254 or any(ch in cal for ch in "/?#\\ "):
            raise ig.IntegrationError("reps must look like sdr-01=ana@acme.example,sdr-02=ben@acme.example")
        if rep in out:
            raise ig.IntegrationError(f"reps names {rep} twice")
        out[rep] = cal
    if len(out) > MAX_REPS:
        raise ig.IntegrationError(f"reps can name at most {MAX_REPS} calendars")
    return out


def zone(settings: Mapping[str, str]) -> ZoneInfo:
    try:
        return ZoneInfo(settings.get("timezone", "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        raise ig.IntegrationError("timezone must be a name such as America/New_York") from None


def hours(settings: Mapping[str, str]) -> tuple[int, int]:
    start, sep, end = settings.get("hours", "9-17").partition("-")
    if not (sep and start.isdigit() and end.isdigit() and 0 <= int(start) < int(end) <= 24):
        raise ig.IntegrationError("hours must look like 9-17 (whole hours, start before end)")
    return int(start), int(end)


def check(settings: Mapping[str, str]) -> None:
    reps(settings), zone(settings), hours(settings)


# --- free slots -------------------------------------------------------------------------------------------------


Busy = list[tuple[datetime, datetime]]


def free_slots(busy: Busy, start: datetime, end: datetime, tz: ZoneInfo, work: tuple[int, int]) -> list[str]:
    """Free 30-minute slots from `start` to `end` (UTC, on the hour or half hour), weekdays inside working hours in
    the business's time zone, overlapping no busy block."""
    start = start.astimezone(UTC)
    slot = start.replace(minute=0 if start.minute < 30 else 30, second=0, microsecond=0)
    slot += SLOT if slot < start else timedelta()
    out = []
    while slot + SLOT <= end:
        local = slot.astimezone(tz)
        minute = local.hour * 60 + local.minute
        in_hours = local.weekday() < 5 and work[0] * 60 <= minute and minute + 30 <= work[1] * 60
        if in_hours and not any(b0 < slot + SLOT and b1 > slot for b0, b1 in busy):
            out.append(slot.strftime("%Y-%m-%dT%H:%M:%SZ"))
        slot += SLOT
    return out


def _when(value: object) -> datetime:
    """An RFC 3339 time, or Graph's "2026-11-30T10:00:00.0000000" (UTC, as requested)."""
    if not isinstance(value, str):
        raise CalendarError("a busy block has no time")
    at = datetime.fromisoformat(value.strip())
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)


def _hold_id(calendar_id: str, submission_id: str) -> str:
    """One id per lead and calendar, whatever the slot: a hold sent again (even for a new slot, after a lost reply)
    is recognised by the provider instead of booking a second event."""
    return hashlib.sha256(f"{calendar_id}|{submission_id}".encode()).hexdigest()


def _utc(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


# --- providers --------------------------------------------------------------------------------------------------


def _google_busy(c: Client, calendar_id: str, start: datetime, end: datetime) -> Busy:
    body = {"timeMin": _utc(start), "timeMax": _utc(end), "items": [{"id": calendar_id}]}
    got = c.call("free_busy", "POST", "/calendar/v3/freeBusy", body=body).json()
    cal = (got.get("calendars") or {}).get(calendar_id) if isinstance(got, Mapping) else None
    if not isinstance(cal, Mapping) or cal.get("errors") or not isinstance(cal.get("busy", []), list):
        raise CalendarError("google: no free/busy for a rep's calendar (check it is shared with the signed-in user)")
    return [(_when(b.get("start")), _when(b.get("end"))) for b in cal.get("busy", []) if isinstance(b, Mapping)]


def _google_events(calendar_id: str) -> str:
    return f"/calendar/v3/calendars/{quote(calendar_id, safe='')}/events"


def _title(submission_id: str) -> str:
    return "GTM Stack test hold (removed at once)" if submission_id.startswith(TRIAL) else "Hold: inbound lead"


def _google_hold(c: Client, calendar_id: str, submission_id: str, slot: datetime) -> str:
    event_id = _hold_id(calendar_id, submission_id)
    body = {"id": event_id, "summary": _title(submission_id), "transparency": "opaque",
            "description": f"Held by GTM Stack for inbound submission {submission_id}.",
            "start": {"dateTime": _utc(slot)}, "end": {"dateTime": _utc(slot + SLOT)}}  # fmt: skip
    try:
        c.call("create_event", "POST", _google_events(calendar_id), body=body)
    except CallFailed as err:
        if err.status != 409:
            raise
        # This lead's hold already exists (a retry after a lost reply): done if it is at this slot.
        held = c.call("get_event", "GET", f"{_google_events(calendar_id)}/{event_id}").json()
        when = (held.get("start") or {}).get("dateTime") if isinstance(held, Mapping) else None
        if _when(when) != slot:
            raise CalendarError("google: this lead already has a hold at another time") from None
    return event_id


def _google_release(c: Client, calendar_id: str, event_id: str) -> None:
    c.call("delete_event", "DELETE", f"{_google_events(calendar_id)}/{quote(event_id, safe='')}")


def _google_can_book(c: Client, calendar_id: str) -> bool:
    got = c.call("calendar_access", "GET", f"/calendar/v3/users/me/calendarList/{quote(calendar_id, safe='')}").json()
    return isinstance(got, Mapping) and got.get("accessRole") in ("owner", "writer")


def _outlook_busy(c: Client, calendar_id: str, start: datetime, end: datetime) -> Busy:
    body = {"schedules": [calendar_id], "availabilityViewInterval": 30,
            "startTime": {"dateTime": start.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            "endTime": {"dateTime": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"}}  # fmt: skip
    got = c.call("get_schedule", "POST", "/v1.0/me/calendar/getSchedule", body=body).json()
    value = got.get("value") if isinstance(got, Mapping) else None
    sched = value[0] if isinstance(value, list) and value and isinstance(value[0], Mapping) else None
    if sched is None or sched.get("error") or not isinstance(sched.get("scheduleItems", []), list):
        raise CalendarError("outlook: no schedule for a rep's calendar (check the signed-in user can see it)")
    return [(_when((i.get("start") or {}).get("dateTime")), _when((i.get("end") or {}).get("dateTime")))
            for i in sched.get("scheduleItems", [])
            if isinstance(i, Mapping) and i.get("status") not in ("free", "workingElsewhere")]  # fmt: skip


def _outlook_hold(c: Client, calendar_id: str, submission_id: str, slot: datetime) -> str:
    body = {"subject": _title(submission_id), "showAs": "busy",
            "body": {"contentType": "text", "content": f"Held by GTM Stack for inbound submission {submission_id}."},
            "start": {"dateTime": slot.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            "end": {"dateTime": (slot + SLOT).strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": "UTC"},
            # Graph keeps one event per transactionId, so a hold sent again is not booked twice.
            "transactionId": _hold_id(calendar_id, submission_id)[:36]}  # fmt: skip
    got = c.call("create_event", "POST", f"/v1.0/users/{quote(calendar_id, safe='')}/events", body=body).json()
    event_id = got.get("id") if isinstance(got, Mapping) else None
    if not isinstance(event_id, str) or not event_id:
        raise CalendarError("outlook: the hold was made but its event id was not returned")
    return event_id


def _outlook_release(c: Client, calendar_id: str, event_id: str) -> None:
    c.call("delete_event", "DELETE", f"/v1.0/users/{quote(calendar_id, safe='')}/events/{quote(event_id, safe='')}")


def _outlook_can_book(c: Client, calendar_id: str) -> bool:
    got = c.call("calendar_info", "GET", f"/v1.0/users/{quote(calendar_id, safe='')}/calendar").json()
    return isinstance(got, Mapping) and got.get("canEdit") is True


BUSY: dict[str, Callable[[Client, str, datetime, datetime], Busy]] = {
    "google_calendar": _google_busy, "outlook": _outlook_busy}  # fmt: skip
HOLD: dict[str, Callable[[Client, str, str, datetime], str]] = {
    "google_calendar": _google_hold, "outlook": _outlook_hold}  # fmt: skip
# shortcut: delete_event is declared for the whole events path; only `trial_hold` calls it, and its approver lets
# through just the hold that run made. Inbound's approver allows create_event only. Narrow the path if another
# caller ever needs deletes.
RELEASE: dict[str, Callable[[Client, str, str], None]] = {
    "google_calendar": _google_release, "outlook": _outlook_release}  # fmt: skip
CAN_BOOK: dict[str, Callable[[Client, str], bool]] = {
    "google_calendar": _google_can_book, "outlook": _outlook_can_book}  # fmt: skip


def _test(name: str) -> Callable[[Client, Mapping[str, str], Mapping[str, str]], str]:
    """Sign in (done by building the client), then for every mapped rep read the next hour of free/busy and check
    the signed-in user may add events, so a calendar shared without edit rights fails now rather than on a lead.
    Nothing is written."""

    def run(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        mapped = reps(settings)
        for rep, cal in mapped.items():
            BUSY[name](c, cal, now, now + timedelta(hours=1))
            if not CAN_BOOK[name](c, cal):
                raise CalendarError(f"{name}: {rep}'s calendar is not shared with edit rights, so holds would fail")
        return f"{name}: signed in; free/busy and edit rights ok for {len(mapped)} rep calendar(s)"

    return run


def _one_calendar(conn: sqlite3.Connection, c: ig.Connection) -> str | None:
    others = [o.provider.name for o in ig.connections(conn, c.tenant, "calendar", enabled_only=True)
              if o.provider.name != c.provider.name]  # fmt: skip
    return f"turn off {others[0]} first: a business books on one calendar system" if others else None


ig.ENABLE_GATES["calendar"] = _one_calendar

ig.register(ig.Provider(
    "google_calendar", "calendar", "Google Calendar", "https://www.googleapis.com", ig.OAUTH_NEEDS,
    reads={"free_busy": "/calendar/v3/freeBusy", "calendar_access": "/calendar/v3/users/me/calendarList",
           "get_event": "/calendar/v3/calendars"},
    writes={"create_event": "/calendar/v3/calendars", "delete_event": "/calendar/v3/calendars"},
    post_reads=frozenset({"free_busy"}),
    settings=("reps", "timezone", "hours"), test=_test("google_calendar"),
    headers=lambda s: {"Authorization": f"Bearer {s['access_token']}"},
    oauth=ig.OAuth("https://oauth2.googleapis.com/token"), check_settings=check))  # fmt: skip
ig.register(ig.Provider(
    "outlook", "calendar", "Outlook (Microsoft 365)", "https://graph.microsoft.com", ig.OAUTH_NEEDS,
    reads={"get_schedule": "/v1.0/me/calendar/getSchedule", "calendar_info": "/v1.0/users"},
    writes={"create_event": "/v1.0/users", "delete_event": "/v1.0/users"}, post_reads=frozenset({"get_schedule"}),
    settings=("reps", "timezone", "hours", "directory_id"), test=_test("outlook"),
    headers=lambda s: {"Authorization": f"Bearer {s['access_token']}"},
    oauth=ig.OAuth("https://login.microsoftonline.com/{directory_id}/oauth2/v2.0/token",
                   "https://graph.microsoft.com/Calendars.ReadWrite https://graph.microsoft.com/Calendars.ReadWrite.Shared"
                   " offline_access"),
    check_settings=check))  # fmt: skip


def trial_hold(conn: sqlite3.Connection, tenant: str, *, transport: Transport, audit: guard.AuditSink,
               monitor: Monitor, approve: Callable[[guard.Action], bool], env: Mapping[str, str] | None = None,
               say: Callable[[str], None] = lambda line: None,
               now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> tuple[str, str]:  # fmt: skip
    """The first real write to a calendar: one hold in the first mapped rep's first free slot from tomorrow on,
    then its removal. Each is a write, so each waits for `approve`; `say` names the rep and the time first. Both
    outcomes go in the connection's events. Returns the rep and the slot that was held."""
    on = ig.connections(conn, tenant, "calendar", enabled_only=True)
    if not on:
        raise ig.IntegrationError("no calendar is on")
    c, name = on[0], on[0].provider.name
    rep, cal_id = next(iter(reps(c.settings).items()))
    only: list[str] = []  # the one event this run may delete: the hold it just made

    def gate(action: guard.Action) -> bool:
        if action.operation == "delete_event" and not (only and action.target.endswith(only[0])):
            return False  # never another event, whatever the person answers
        return approve(action)

    client = ig.client(c, transport=transport, audit=audit, monitor=monitor, approve=gate, env=env)
    start = now().replace(second=0, microsecond=0) + timedelta(days=1)
    end = start + timedelta(days=7)
    slots = free_slots(BUSY[name](client, cal_id, start, end), start, end, zone(c.settings), hours(c.settings))
    if not slots:
        raise CalendarError(f"{name}: {rep} has no free slot in the week from tomorrow")
    local = _when(slots[0]).astimezone(zone(c.settings)).strftime("%a %b %d, %H:%M %Z")
    say(f"{name}: test hold for {rep} ({cal_id}) at {local}, 30 minutes, removed right after")
    # The id carries the time of the run, so a second run never meets the first one's deleted event.
    event_id = HOLD[name](client, cal_id, f"{TRIAL}{now().strftime('%Y%m%dT%H%M%S%f')}", _when(slots[0]))
    only.append(f"/events/{quote(event_id, safe='')}")
    try:
        RELEASE[name](client, cal_id, event_id)
    except (CallFailed, guard.GuardRefused) as err:
        with conn:
            ig._event(conn, tenant, name, "calendar test hold left", f"{rep} at {slots[0]}")
        raise CalendarError(f"{name}: the test hold at {local} is still on {rep}'s calendar; remove it by hand "
                            f"({type(err).__name__})") from err  # fmt: skip
    with conn:
        ig._event(conn, tenant, name, "calendar test hold made and removed", f"{rep} at {slots[0]}")
    return rep, slots[0]


# --- Inbound's calendar -----------------------------------------------------------------------------------------


class CalendarTransport:
    """Answers inbound's calendar client from the business's connected calendar:

        GET  /v1/calendars/<rep>/free?from=&to=   -> free slots from now on, as inbound's list of "...Z" times
        POST /v1/calendars/<rep>/holds            -> a hold event on the rep's calendar (201)

    A rep with no mapped calendar is 404 and a provider failure is 503, so inbound falls back as it does for any
    calendar outage. Inbound's own guard asks a person before a hold is sent here; that one yes lets exactly this
    one event through the provider's guard, so nobody is asked twice. Each provider call gets one try and inbound's
    timeout, so inbound's time budget holds, and an expired sign-in is renewed once."""

    def __init__(self, conn: sqlite3.Connection, tenant: str, *, transport: Transport, audit: guard.AuditSink,
                 monitor: Monitor, env: Mapping[str, str] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:  # fmt: skip
        on = ig.connections(conn, tenant, "calendar", enabled_only=True)
        if not on:
            raise ig.IntegrationError("no calendar is on")
        self.connection = on[0]
        self.reps, self.tz, self.hours = reps(on[0].settings), zone(on[0].settings), hours(on[0].settings)
        self._transport, self._audit, self._monitor, self._env, self.now = transport, audit, monitor, env, now
        self._client: Client | None = None
        self._approved: str | None = None  # the one event URL inbound's approved hold may create

    def _approve(self, action: guard.Action) -> bool:
        return action.operation == "create_event" and action.target == self._approved

    def _call(self, timeout: float, fn: Callable[[Client], Any]) -> Any:
        for fresh in (False, True):
            if self._client is None or fresh:
                self._client = ig.client(self.connection, transport=self._transport, audit=self._audit,
                                         monitor=self._monitor, approve=self._approve, env=self._env, attempts=1,
                                         timeout=timeout)  # fmt: skip
            self._client.timeout = timeout
            try:
                return fn(self._client)
            except CallFailed as err:
                if err.status != 401 or fresh:  # 401: the hour-long sign-in ran out; sign in again once
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    def send(self, request: Request, timeout: float) -> Response:
        parts = urlsplit(request.url)
        segs = parts.path.strip("/").split("/")
        if len(segs) != 4 or segs[:2] != ["v1", "calendars"] or segs[3] not in ("free", "holds"):
            return Response(404, {}, b"")
        cal = self.reps.get(segs[2])
        if cal is None:
            return Response(404, {}, b"")
        name = self.connection.provider.name
        try:
            if segs[3] == "free" and request.method == "GET":
                q = parse_qs(parts.query)
                start, end = max(_when(q["from"][0]), self.now()), _when(q["to"][0])
                if not timedelta(0) < end - start <= MAX_WINDOW:
                    return Response(400, {}, b"")
                busy = self._call(timeout, lambda c: BUSY[name](c, cal, start, end))
                free = free_slots(busy, start, end, self.tz, self.hours)
                return Response(200, {"Content-Type": "application/json"}, json.dumps(free).encode())
            if segs[3] == "holds" and request.method == "POST":
                body = json.loads(request.body or b"{}")
                sid, slot = str(body["submission_id"]), _when(str(body["slot"]))
                if slot < self.now():
                    return Response(409, {}, b"")  # the slot has passed: inbound picks a new one on retry
                base = ig.base_url(self.connection)
                self._approved = base + (_google_events(cal) if name == "google_calendar"
                                         else f"/v1.0/users/{quote(cal, safe='')}/events")  # fmt: skip
                try:
                    self._call(timeout, lambda c: HOLD[name](c, cal, sid, slot))
                finally:
                    self._approved = None
                return Response(201, {}, b"")
        except (KeyError, IndexError, ValueError, TypeError, AttributeError):
            return Response(400, {}, b"")
        except (CallFailed, ig.IntegrationError, guard.GuardRefused, OSError):
            return Response(503, {}, b"")
        return Response(405, {}, b"")
