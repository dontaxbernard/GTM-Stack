import json
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from gtm_stack import calendar_booking as cal
from gtm_stack import connections as ig
from gtm_stack import copilot, inbound
from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client, Monitor, Request, Response
from gtm_stack.data import sample_data, warehouse

ENV = {"GTM_ACME_CAL_ID": "app-id", "GTM_ACME_CAL_SECRET": "app-pass", "GTM_ACME_CAL_REFRESH": "refresh-1"}
REFS = {"client_id": "env:GTM_ACME_CAL_ID", "client_secret": "env:GTM_ACME_CAL_SECRET",
        "refresh_token": "env:GTM_ACME_CAL_REFRESH"}  # fmt: skip
REPS = "sdr-01=ana@acme.test,sdr-02=ben@acme.test,sdr-03=cy@acme.test,sdr-04=di@acme.test,ae-01=ed@acme.test"
GOOGLE = {"reps": REPS, "timezone": "America/New_York", "hours": "9-17"}
OUTLOOK = {"reps": REPS, "directory_id": "contoso-tenant"}
MON = datetime(2026, 11, 30, 14, 0, tzinfo=UTC)  # Monday, 9:00 in New York


class Fake:
    """Answers by URL path (a callable route sees the request); records every request."""

    def __init__(self, routes: Mapping[str, Any] | None = None) -> None:
        self.routes = dict(routes or {})
        self.sent: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        route = self.routes.get(urlsplit(request.url).path, (404, None))
        status, body = route(request) if callable(route) else route
        return Response(status, {}, json.dumps(body).encode())


TOKEN = {"/token": (200, {"access_token": "at-1", "expires_in": 3599})}
MS_TOKEN = {"/contoso-tenant/oauth2/v2.0/token": (200, {"access_token": "at-2"})}


def google_free(busy: list[dict[str, str]] | None = None) -> dict[str, Any]:
    """Free/busy for whichever calendar is asked, and writer access to every mapped calendar."""
    routes: dict[str, Any] = {"/calendar/v3/freeBusy": lambda r: (200, {"calendars": {
        json.loads(r.body)["items"][0]["id"]: {"busy": busy or []}}})}  # fmt: skip
    for pair in REPS.split(","):
        cal_id = pair.split("=")[1].replace("@", "%40")
        routes[f"/calendar/v3/users/me/calendarList/{cal_id}"] = (200, {"accessRole": "writer"})
    return routes


def outlook_ok(items: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    routes: dict[str, Any] = {"/v1.0/me/calendar/getSchedule": (200, {"value": [{"scheduleItems": items or []}]})}
    for pair in REPS.split(","):
        routes[f"/v1.0/users/{pair.split('=')[1].replace('@', '%40')}/calendar"] = (200, {"canEdit": True})
    return routes


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def transport(conn: sqlite3.Connection, fake: Fake, now: datetime = MON) -> cal.CalendarTransport:
    return cal.CalendarTransport(conn, "acme", transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                                 now=lambda: now)  # fmt: skip


def on(conn: sqlite3.Connection, name: str, settings: Mapping[str, str], fake: Fake) -> None:
    ig.connect(conn, "acme", name, REFS, settings=settings)
    ok, detail = ig.test(conn, "acme", name, transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                         sleep=lambda s: None)  # fmt: skip
    assert ok, detail
    ig.enable(conn, "acme", name)


# --- settings -----------------------------------------------------------------------------------------------------


def test_settings_are_parsed_and_bad_ones_refused_at_connect(conn: sqlite3.Connection) -> None:
    assert cal.reps({"reps": "sdr-01 = ana@acme.test, ae-01=ed@acme.test"}) == {
        "sdr-01": "ana@acme.test", "ae-01": "ed@acme.test"}  # fmt: skip
    assert cal.zone({}) == ZoneInfo("UTC") and cal.hours({}) == (9, 17) and cal.hours({"hours": "0-24"}) == (0, 24)
    for bad, match in [({"reps": ""}, "reps must"), ({"reps": "sdr-01"}, "reps must"),
                       ({"reps": "Bad Rep=a@x.test"}, "reps must"), ({"reps": "sdr-01=a/b"}, "reps must"),
                       ({"reps": "sdr-01=a@x.test,sdr-01=b@x.test"}, "twice"),
                       ({"reps": "sdr-01=a@x.test", "timezone": "Mars/Base"}, "timezone"),
                       ({"reps": "sdr-01=a@x.test", "hours": "17-9"}, "hours"),
                       ({"reps": "sdr-01=a@x.test", "hours": "9to5"}, "hours")]:  # fmt: skip
        with pytest.raises(ig.IntegrationError, match=match):
            ig.connect(conn, "acme", "google_calendar", REFS, settings=bad)
    many = ",".join(f"r{i}=r{i}@x.test" for i in range(cal.MAX_REPS + 1))
    with pytest.raises(ig.IntegrationError, match="at most"):
        cal.reps({"reps": many})
    assert not conn.execute("SELECT 1 FROM integrations").fetchall()


def test_an_oauth_provider_must_need_the_app_and_refresh_token() -> None:
    p = ig.Provider("half", "calendar", "Half", "https://x.test", ("client_id",), {}, test=lambda c, s, o: "",
                    headers=dict, oauth=ig.OAuth("https://x.test/token"))  # fmt: skip
    with pytest.raises(ValueError, match="OAuth provider needs client_id, client_secret, refresh_token"):
        ig.register(p)
    app = ig.OAuth("https://x.test/token", grant="client_credentials")
    with pytest.raises(ValueError, match=r"needs client_id, client_secret$"):
        ig.register(replace(p, oauth=app))


# --- sign-in ------------------------------------------------------------------------------------------------------


def test_sign_in_trades_the_refresh_token_with_a_form_and_keeps_nothing(conn: sqlite3.Connection) -> None:
    fake = Fake({**TOKEN, **google_free()})
    on(conn, "google_calendar", GOOGLE, fake)
    token = fake.sent[0]
    assert token.url == "https://oauth2.googleapis.com/token" and token.method == "POST"
    assert token.headers["Content-Type"] == "application/x-www-form-urlencoded"
    assert "Idempotency-Key" not in token.headers  # it would be a hash of the secrets
    assert parse_qs((token.body or b"").decode()) == {"grant_type": ["refresh_token"], "client_id": ["app-id"],
                                                     "client_secret": ["app-pass"], "refresh_token": ["refresh-1"]}
    # Five reps: free/busy and edit rights for each, all with the access token, and nothing written.
    assert all(r.headers["Authorization"] == "Bearer at-1" for r in fake.sent[1:]) and len(fake.sent) == 11
    assert not any(r.method == "POST" and "/events" in r.url for r in fake.sent)
    stored = json.dumps([list(r) for r in conn.execute("SELECT * FROM integrations")])
    assert not any(v in stored for v in ("app-pass", "refresh-1", "at-1"))
    assert ig.get(conn, "acme", "google_calendar").status == "ok"


def test_outlook_signs_in_at_the_businesss_own_directory_with_its_scope(conn: sqlite3.Connection) -> None:
    fake = Fake({**MS_TOKEN, **outlook_ok()})
    on(conn, "outlook", OUTLOOK, fake)
    form = parse_qs((fake.sent[0].body or b"").decode())
    assert fake.sent[0].url == "https://login.microsoftonline.com/contoso-tenant/oauth2/v2.0/token"
    assert form["scope"] == ["https://graph.microsoft.com/Calendars.ReadWrite "
                             "https://graph.microsoft.com/Calendars.ReadWrite.Shared offline_access"]


READ_ONLY = {**TOKEN, **google_free(), "/calendar/v3/users/me/calendarList/ana%40acme.test": (200, {"accessRole":
                                                                                                    "freeBusyReader"})}


@pytest.mark.parametrize(("routes", "detail"), [
    ({"/token": (400, {"error": "invalid_grant"})},
     "google_calendar: sign-in failed, HTTP 400 (sign in again: the refresh token was revoked or expired)"),
    ({"/token": (500, {})}, "google_calendar: sign-in failed, HTTP 500"),
    ({"/token": (200, {"token_type": "Bearer"})}, "google_calendar: sign-in gave no access token"),
    ({"/token": (200, ["at"])}, "google_calendar: sign-in gave no access token"),
    ({**TOKEN, "/calendar/v3/freeBusy": (200, {"calendars": {"ana@acme.test": {"errors": [{"reason": "notFound"}]}}})},
     "google: no free/busy for a rep's calendar (check it is shared with the signed-in user)"),
    (READ_ONLY, "google_calendar: sdr-01's calendar is not shared with edit rights, so holds would fail"),
])  # fmt: skip
def test_a_failed_sign_in_or_a_calendar_it_cannot_book_fails_the_test(conn: sqlite3.Connection,
                                                                      routes: dict[str, Any], detail: str) -> None:
    ig.connect(conn, "acme", "google_calendar", REFS, settings=GOOGLE)
    ok, got = ig.test(conn, "acme", "google_calendar", transport=Fake(routes), audit=guard.ListAudit(),
                      monitor=Monitor(), env=ENV, sleep=lambda s: None)  # fmt: skip
    assert (ok, got) == (False, detail)


class HtmlSignIn(Fake):
    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        return Response(200, {"Content-Type": "text/html"}, b"<html>proxy</html>")


def test_a_sign_in_reply_that_is_not_json_is_a_failed_sign_in(conn: sqlite3.Connection) -> None:
    c = ig.connect(conn, "acme", "google_calendar", REFS, settings=GOOGLE)
    with pytest.raises(ig.IntegrationError, match="sign-in reply was not JSON"):
        ig.client(c, transport=HtmlSignIn(), audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                  sleep=lambda s: None)  # fmt: skip


def test_outlook_needs_its_directory_id_and_edit_rights(conn: sqlite3.Connection) -> None:
    ig.connect(conn, "acme", "outlook", REFS, settings={"reps": REPS})
    ok, detail = ig.test(conn, "acme", "outlook", transport=Fake(), audit=guard.ListAudit(), monitor=Monitor(),
                         env=ENV)  # fmt: skip
    assert (ok, detail) == (False, "outlook: a setting the sign-in address needs is missing")
    ig.connect(conn, "acme", "outlook", REFS, settings=OUTLOOK)
    routes = {**MS_TOKEN, **outlook_ok(), "/v1.0/users/ana%40acme.test/calendar": (200, {"canEdit": False})}
    ok, detail = ig.test(conn, "acme", "outlook", transport=Fake(routes), audit=guard.ListAudit(), monitor=Monitor(),
                         env=ENV)  # fmt: skip
    assert not ok and "not shared with edit rights" in detail


def test_a_business_books_on_one_calendar_system(conn: sqlite3.Connection) -> None:
    on(conn, "google_calendar", GOOGLE, Fake({**TOKEN, **google_free()}))
    ig.connect(conn, "acme", "outlook", REFS, settings=OUTLOOK)
    ig.test(conn, "acme", "outlook", transport=Fake({**MS_TOKEN, **outlook_ok()}), audit=guard.ListAudit(),
            monitor=Monitor(), env=ENV)  # fmt: skip
    with pytest.raises(ig.IntegrationError, match="turn off google_calendar first"):
        ig.enable(conn, "acme", "outlook")
    ig.disable(conn, "acme", "google_calendar")
    assert ig.enable(conn, "acme", "outlook").enabled
    assert ig.enable(conn, "acme", "outlook").enabled  # turning the same one on again is fine


def test_a_read_cannot_reach_the_event_endpoints() -> None:
    for name, read, url in [
        ("google_calendar", "free_busy", "https://www.googleapis.com/calendar/v3/calendars/a/events"),
        ("outlook", "get_schedule", "https://graph.microsoft.com/v1.0/users/a/events"),
    ]:
        policy = ig.REGISTRY[name].policy()
        assert guard.decide(guard.Action(name, read, "POST", url), policy).rule_id == "GG7"
        assert guard.decide(guard.Action(name, "create_event", "POST", url), policy).decision is guard.Decision.ASK
    google = ig.REGISTRY["google_calendar"].policy()
    get = guard.Action("google_calendar", "get_event", "POST", "https://www.googleapis.com/calendar/v3/calendars/a/events")
    assert guard.decide(get, google).rule_id == "GG4"  # a read can't be sent as a POST


# --- free slots ---------------------------------------------------------------------------------------------------


def test_free_slots_keep_to_working_hours_in_the_businesss_zone_and_skip_busy_blocks() -> None:
    ny = ZoneInfo("America/New_York")
    busy = [(MON + timedelta(minutes=30), MON + timedelta(minutes=90))]  # 9:30-10:30 New York
    got = cal.free_slots(busy, MON - timedelta(minutes=50), MON + timedelta(hours=2, minutes=10), ny, (9, 17))
    assert got == ["2026-11-30T14:00:00Z", "2026-11-30T15:30:00Z"]
    assert cal.free_slots([], MON + timedelta(minutes=7), MON + timedelta(hours=1), ny, (9, 17)) == [
        "2026-11-30T14:30:00Z"]  # fmt: skip
    friday_end = datetime(2026, 12, 4, 21, 30, tzinfo=UTC)  # 16:30 New York
    weekend = cal.free_slots([], friday_end, friday_end + timedelta(days=2, hours=17, minutes=30), ny, (9, 17))
    assert weekend == ["2026-12-04T21:30:00Z", "2026-12-07T14:00:00Z", "2026-12-07T14:30:00Z"]
    late = datetime(2026, 11, 30, 23, 0, tzinfo=UTC)
    assert cal.free_slots([], late, late + timedelta(hours=1, minutes=30), ZoneInfo("UTC"), (0, 24)) == [
        "2026-11-30T23:00:00Z", "2026-11-30T23:30:00Z", "2026-12-01T00:00:00Z"]  # fmt: skip


# --- Build 5's calendar -------------------------------------------------------------------------------------------


def free_request(rep: str, start: datetime, end: datetime) -> Request:
    q = f"from={start.isoformat()}&to={end.isoformat()}".replace("+", "%2B")
    return Request("GET", f"{inbound.CALENDAR_BASE}/v1/calendars/{rep}/free?{q}", {})


def hold_request(rep: str, body: Any) -> Request:
    return Request("POST", f"{inbound.CALENDAR_BASE}/v1/calendars/{rep}/holds", {}, json.dumps(body).encode())


ANA_EVENTS = "/calendar/v3/calendars/ana%40acme.test/events"


def test_the_transport_answers_free_slots_and_books_holds_on_google(conn: sqlite3.Connection) -> None:
    busy = [{"start": "2026-11-30T14:30:00Z", "end": "2026-11-30T15:00:00Z"}]
    fake = Fake({**TOKEN, **google_free(busy), ANA_EVENTS: (200, {})})
    on(conn, "google_calendar", GOOGLE, Fake({**TOKEN, **google_free()}))
    t = transport(conn, fake)
    got = t.send(free_request("sdr-01", MON - timedelta(hours=2), MON + timedelta(hours=1, minutes=30)), 2.0)
    assert got.json() == ["2026-11-30T14:00:00Z", "2026-11-30T15:00:00Z"]  # nothing before now
    assert json.loads(fake.sent[-1].body or b"")["timeMin"] == "2026-11-30T14:00:00Z"
    hold = {"submission_id": "s1", "slot": "2026-11-30T14:00:00Z"}
    assert t.send(hold_request("sdr-01", hold), 2.0).status == 201  # one approval, given by Build 5's guard
    event = json.loads(fake.sent[-1].body or b"")
    assert event["start"] == {"dateTime": "2026-11-30T14:00:00Z"} and event["end"] == {"dateTime": "2026-11-30T14:30:00Z"}
    assert "@" not in json.dumps({k: v for k, v in event.items() if k != "id"})  # no prospect, no emails
    assert fake.sent[-1].headers["Idempotency-Key"]
    # Sent again (a lost reply): Google says the hold exists; it is at this slot, so it counts as booked.
    fake.routes[ANA_EVENTS] = (409, {})
    fake.routes[f"{ANA_EVENTS}/{event['id']}"] = (200, {"start": {"dateTime": "2026-11-30T09:00:00-05:00"}})
    assert t.send(hold_request("sdr-01", hold), 2.0).status == 201
    # ...but the same lead at a new slot is not booked twice.
    assert t.send(hold_request("sdr-01", {**hold, "slot": "2026-11-30T15:00:00Z"}), 2.0).status == 503
    assert json.loads(fake.sent[-2].body or b"")["id"] == event["id"]
    fake.routes[ANA_EVENTS] = (403, {})
    assert t.send(hold_request("sdr-01", {"submission_id": "s2", "slot": "2026-11-30T15:00:00Z"}), 2.0).status == 503
    assert t.send(hold_request("sdr-01", {"submission_id": "s3", "slot": "2026-11-30T13:30:00Z"}), 2.0).status == 409
    # Outside an approved hold the provider's guard refuses an event outright.
    assert not t._approve(guard.Action("google_calendar", "create_event", "POST", "https://www.googleapis.com" + ANA_EVENTS))


def test_the_transport_signs_in_again_once_when_the_hour_runs_out(conn: sqlite3.Connection) -> None:
    on(conn, "google_calendar", GOOGLE, Fake({**TOKEN, **google_free()}))
    calls = {"n": 0}

    def free_busy(r: Request) -> tuple[int, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            return 401, {}
        return 200, {"calendars": {"ana@acme.test": {"busy": []}}}

    fake = Fake({**TOKEN, "/calendar/v3/freeBusy": free_busy})
    t = transport(conn, fake)
    assert t.send(free_request("sdr-01", MON, MON + timedelta(hours=1)), 1.5).status == 200
    assert [urlsplit(r.url).path for r in fake.sent].count("/token") == 2
    assert all(t._client is not None and t._client.timeout == 1.5 and t._client.attempts == 1 for _ in [0])
    fake.routes["/calendar/v3/freeBusy"] = (401, {})
    assert t.send(free_request("sdr-01", MON, MON + timedelta(hours=1)), 1.5).status == 503  # only once


def test_the_transport_books_on_outlook_with_a_transaction_id(conn: sqlite3.Connection) -> None:
    items = [{"status": "busy", "start": {"dateTime": "2026-11-30T14:00:00.0000000"},
              "end": {"dateTime": "2026-11-30T14:30:00.0000000"}},
             {"status": "free", "start": {"dateTime": "2026-11-30T14:30:00.0000000"},
              "end": {"dateTime": "2026-11-30T15:00:00.0000000"}}]  # fmt: skip
    fake = Fake({**MS_TOKEN, **outlook_ok(items), "/v1.0/users/ana%40acme.test/events": (201, {"id": "evt-1"})})
    on(conn, "outlook", {**OUTLOOK, "timezone": "UTC", "hours": "14-16"}, Fake({**MS_TOKEN, **outlook_ok()}))
    t = transport(conn, fake)
    assert t.send(free_request("sdr-01", MON, MON + timedelta(hours=1)), 2.0).json() == ["2026-11-30T14:30:00Z"]
    asked = json.loads(fake.sent[-1].body or b"")
    assert asked["schedules"] == ["ana@acme.test"] and asked["startTime"] == {"dateTime": "2026-11-30T14:00:00",
                                                                              "timeZone": "UTC"}  # fmt: skip
    hold = {"submission_id": "s1", "slot": "2026-11-30T14:30:00Z"}
    assert t.send(hold_request("sdr-01", hold), 2.0).status == 201
    first = json.loads(fake.sent[-1].body or b"")["transactionId"]
    assert t.send(hold_request("sdr-01", {**hold, "slot": "2026-11-30T15:00:00Z"}), 2.0).status == 201
    assert len(first) == 36 and json.loads(fake.sent[-1].body or b"")["transactionId"] == first  # one event per lead
    fake.routes["/v1.0/me/calendar/getSchedule"] = (200, {"value": [{"error": {"message": "no access"}}]})
    assert t.send(free_request("sdr-01", MON, MON + timedelta(hours=1)), 2.0).status == 503


def test_the_transport_refuses_what_build_5_never_sends(conn: sqlite3.Connection) -> None:
    with pytest.raises(ig.IntegrationError, match="no calendar is on"):
        transport(conn, Fake())
    fake = Fake({**TOKEN, **google_free()})
    on(conn, "google_calendar", GOOGLE, fake)
    t = transport(conn, fake)
    base = inbound.CALENDAR_BASE
    assert t.send(Request("GET", f"{base}/v2/other", {}), 1.0).status == 404
    assert t.send(Request("GET", f"{base}/v1/calendars/sdr-01/events", {}), 1.0).status == 404
    assert t.send(free_request("nobody", MON, MON + timedelta(hours=1)), 1.0).status == 404  # no mapped calendar
    assert t.send(free_request("sdr-01", MON, MON + timedelta(days=15)), 1.0).status == 400  # window too long
    assert t.send(free_request("sdr-01", MON, MON), 1.0).status == 400
    assert t.send(Request("GET", f"{base}/v1/calendars/sdr-01/free?from=x", {}), 1.0).status == 400
    assert t.send(Request("DELETE", f"{base}/v1/calendars/sdr-01/holds", {}), 1.0).status == 405
    assert t.send(hold_request("sdr-01", {"slot": "2026-11-30T14:00:00Z"}), 1.0).status == 400
    assert t.send(hold_request("sdr-01", {"submission_id": "s", "slot": 5}), 1.0).status == 400
    fake.routes["/calendar/v3/freeBusy"] = (200, ["not", "an", "object"])
    assert t.send(free_request("sdr-02", MON, MON + timedelta(hours=1)), 1.0).status == 503
    with pytest.raises(cal.CalendarError):
        cal._when(None)
    assert cal._when("2026-11-30T09:00:00-05:00") == MON


def test_build_5_books_on_the_businesss_own_calendar_once_a_person_approves(conn: sqlite3.Connection,
                                                                            tmp_path: Any) -> None:
    received = datetime(2026, 11, 27, 10, tzinfo=UTC)
    fake = Fake({**TOKEN, **google_free(), ANA_EVENTS: (200, {})})
    on(conn, "google_calendar", {**GOOGLE, "timezone": "UTC", "hours": "0-24"}, Fake({**TOKEN, **google_free()}))
    ds = sample_data.generate(200)
    for name, rows in ds.tables.items():
        warehouse.load(conn, name, rows)
    tables = {t: warehouse.rows(conn, t) for t in ("accounts", "contacts", "signals", "opportunities", "touches")}
    corpus = copilot.build_corpus(tables, [], now=sample_data.AS_OF)
    sub = {"submission_id": "s1", "channel": "form", "received_at": "2026-11-27T10:00:00Z",
           "email": "buyer@newco-0001.test", "message": "Can we get a demo?", "website": ""}  # fmt: skip
    dlq = guard.DeadLetterQueue(tmp_path / "dlq.json")

    def run(approve: Any) -> tuple[inbound.Result, dict[str, Client]]:
        clock, audit, monitor = inbound.SimClock(), guard.ListAudit(), Monitor()
        clients = inbound.inbound_clients(clock, inbound.Outages(), audit=audit, monitor=monitor,
                                          crm=inbound.MockCRM(), approve=approve,
                                          calendar=transport(conn, fake, now=received))  # fmt: skip
        res = inbound.process(conn, [sub], clients=clients, clock=clock, corpus=corpus,
                              model=copilot.MockModel(copilot.load_prompt(copilot.ACCEPTED)), dlq=dlq,
                              monitor=monitor, allow_test_domains=True)  # fmt: skip
        return res, clients

    res, _ = run(None)
    lead = res.leads[0]
    assert lead.slot == "2026-11-27T10:30:00Z" and not lead.fallbacks
    assert not any("/events" in r.url for r in fake.sent)  # no yes yet: the hold waits
    _, clients = run(lambda a: True)  # a person approves; the next run sends the waiting writes
    writes = inbound.retry_writes(conn, clients, dlq, now=received)
    assert writes["written"] >= 1 and sum("/events" in r.url for r in fake.sent) == 1


def test_a_client_sends_a_body_or_a_form_never_both() -> None:
    c = Client("x", "https://x.test", guard.Policy(reads={"x": frozenset({"r"})}), transport=Fake(),
               audit=guard.ListAudit(), monitor=Monitor())  # fmt: skip
    with pytest.raises(ValueError, match="not two of them"):
        c.call("r", "POST", "/", body={"a": 1}, form={"b": "2"})
    with pytest.raises(CallFailed):
        c.call("r", "GET", "/missing")


# --- the first real write: a test hold, then its removal --------------------------------------------------------


class Deletes(Fake):
    """Also answers a DELETE of any event under a calendar's events path (the event id isn't known in advance)."""

    def __init__(self, routes: Mapping[str, Any], delete: tuple[int, Any] = (204, None)) -> None:
        super().__init__(routes)
        self.delete = delete

    def send(self, request: Request, timeout: float) -> Response:
        if request.method != "DELETE":
            return super().send(request, timeout)
        self.sent.append(request)
        return Response(self.delete[0], {}, json.dumps(self.delete[1]).encode())


def trial(conn: sqlite3.Connection, fake: Fake, approve: Any) -> tuple[tuple[str, str], list[Any]]:
    audit = guard.ListAudit()
    got = cal.trial_hold(conn, "acme", transport=fake, audit=audit, monitor=Monitor(), approve=approve, env=ENV,
                         now=lambda: MON)  # fmt: skip
    return got, audit.records


def test_a_trial_hold_books_the_first_free_slot_from_tomorrow_then_removes_it(conn: sqlite3.Connection) -> None:
    fake = Deletes({**TOKEN, **google_free([{"start": "2026-12-01T14:00:00Z", "end": "2026-12-01T15:00:00Z"}]),
                    ANA_EVENTS: (200, {})})  # fmt: skip
    on(conn, "google_calendar", GOOGLE, Fake({**TOKEN, **google_free()}))
    asked: list[str] = []

    def approve(action: guard.Action) -> bool:
        asked.append(action.operation)
        return True

    (rep, slot), records = trial(conn, fake, approve)
    assert (rep, slot) == ("sdr-01", "2026-12-01T15:00:00Z")  # Tuesday 10:00 in New York: 9:00 to 10:00 is busy
    assert asked == ["create_event", "delete_event"]
    made, gone = [r for r in fake.sent if r.method in ("POST", "DELETE") and "/events" in r.url]
    event_id = json.loads(made.body or b"")["id"]
    assert gone.url.endswith(f"{ANA_EVENTS}/{event_id}") and json.loads(made.body or b"")["start"] == {
        "dateTime": "2026-12-01T15:00:00Z"}
    assert json.loads(made.body or b"")["summary"] == "GTM Stack test hold (removed at once)"
    assert [e["event"] for e in ig.events(conn, "acme")][-1] == "calendar test hold made and removed"
    assert [(r["operation"], r["outcome"]) for r in records if r["rule_id"] == "GG6"] == [
        ("create_event", "allowed"), ("delete_event", "allowed")]


def test_a_trial_hold_on_outlook_removes_the_event_by_the_id_graph_returns(conn: sqlite3.Connection) -> None:
    fake = Deletes({**MS_TOKEN, **outlook_ok(), "/v1.0/users/ana%40acme.test/events": (201, {"id": "AAMk=1"})})
    on(conn, "outlook", OUTLOOK, Fake({**MS_TOKEN, **outlook_ok()}))
    (rep, slot), _ = trial(conn, fake, lambda a: True)
    assert (rep, slot) == ("sdr-01", "2026-12-01T14:00:00Z")  # UTC by default, 9 to 17: tomorrow from Monday 14:00
    assert fake.sent[-1].method == "DELETE" and fake.sent[-1].url.endswith("/v1.0/users/ana%40acme.test/events/AAMk%3D1")
    fake.routes["/v1.0/users/ana%40acme.test/events"] = (201, {})
    with pytest.raises(cal.CalendarError, match="event id was not returned"):
        trial(conn, fake, lambda a: True)


def test_a_trial_hold_waits_for_a_yes_and_says_when_one_is_left_behind(conn: sqlite3.Connection) -> None:
    fake = Deletes({**TOKEN, **google_free(), ANA_EVENTS: (200, {})})
    on(conn, "google_calendar", GOOGLE, Fake({**TOKEN, **google_free()}))
    with pytest.raises(guard.GuardRefused) as err:
        trial(conn, fake, lambda a: False)
    assert err.value.result.rule_id == "GG6" and not [r for r in fake.sent if r.method in ("POST", "DELETE")
                                                       and "/events" in r.url]  # fmt: skip
    with pytest.raises(cal.CalendarError, match=r"at Tue Dec 01, 09:00 EST is still on sdr-01's calendar; remove it by "
                                                 r"hand \(GuardRefused\)"):  # fmt: skip
        trial(conn, fake, lambda a: a.operation == "create_event")
    assert [e["event"] for e in ig.events(conn, "acme")][-1] == "calendar test hold left"
    fake.delete = (500, {"error": "down"})
    with pytest.raises(cal.CalendarError, match=r"remove it by hand \(CallFailed\)"):
        trial(conn, fake, lambda a: True)


def test_a_trial_hold_deletes_only_the_event_it_made(conn: sqlite3.Connection,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    fake = Deletes({**TOKEN, **google_free(), ANA_EVENTS: (200, {})})
    on(conn, "google_calendar", GOOGLE, Fake({**TOKEN, **google_free()}))
    monkeypatch.setitem(cal.RELEASE, "google_calendar",
                        lambda c, cal_id, event_id: cal._google_release(c, cal_id, "someone-elses-meeting"))
    with pytest.raises(cal.CalendarError, match=r"remove it by hand \(GuardRefused\)"):
        trial(conn, fake, lambda a: True)  # the person said yes to everything; the other event is still refused
    assert not [r for r in fake.sent if r.method == "DELETE"]


def test_a_trial_hold_needs_a_calendar_on_and_a_free_slot(conn: sqlite3.Connection) -> None:
    with pytest.raises(ig.IntegrationError, match="no calendar is on"):
        trial(conn, Fake(), lambda a: True)
    on(conn, "google_calendar", GOOGLE, Fake({**TOKEN, **google_free()}))
    week = [{"start": "2026-12-01T00:00:00Z", "end": "2026-12-09T00:00:00Z"}]
    with pytest.raises(cal.CalendarError, match="sdr-01 has no free slot in the week from tomorrow"):
        trial(conn, Fake({**TOKEN, **google_free(week)}), lambda a: True)


def test_command_line_calendar_test_holds_and_removes_after_each_yes(tmp_path: Any) -> None:
    from gtm_stack.cli import connect as cli

    db, out = str(tmp_path / "w.db"), list[str]()
    c = warehouse.connect(db)
    warehouse.migrate(c)
    on(c, "google_calendar", {**GOOGLE, "timezone": "UTC", "hours": "0-24"}, Fake({**TOKEN, **google_free()}))
    c.close()
    fake, prompts = Deletes({**TOKEN, **google_free(), ANA_EVENTS: (200, {})}), list[str]()

    def run(answers: list[str]) -> int:
        def ask(prompt: str) -> str:
            prompts.append(prompt)
            return answers.pop(0)

        return cli.run(["--db", db, "--tenant", "acme", "calendar-test"], transport=fake, env=ENV, say=out.append,
                       ask=ask)  # fmt: skip

    assert run(["no"]) == 1 and out[-1] == "not held: you said no, so nothing was written"
    assert out[-2].startswith("google_calendar: test hold for sdr-01 (ana@acme.test) at ")
    assert run(["yes", "yes"]) == 0 and out[-1].startswith("held and removed: sdr-01's calendar, ")
    assert prompts[1:3] == ["Put this test hold on the calendar? Type yes: ", "Remove it now? Type yes: "]
    assert run(["yes", "no"]) == 1 and "still on sdr-01's calendar; remove it by hand" in out[-1]
    fake.routes[ANA_EVENTS] = (403, {"error": "forbidden"})
    assert run(["yes"]) == 1 and out[-1].startswith("not held: the calendar answered HTTP 403")
