"""Protecting the sending domain: bounces, complaints, opt-outs, per-company limits, domain blocks and the pause."""

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack import email_sending as mail
from gtm_stack.cli import connect as cli
from gtm_stack.core.client import Client, Monitor, Request, Response
from gtm_stack.data import warehouse
from gtm_stack.email_sending import health

ENV = {"GTM_ACME_ID": "cid", "GTM_ACME_SECRET": "csecret", "GTM_ACME_REFRESH": "rtok", "GTM_ACME_KEY": "k-value",
       "GTM_SENDING_MODE": "live"}
OAUTH = {"client_id": "env:GTM_ACME_ID", "client_secret": "env:GTM_ACME_SECRET", "refresh_token": "env:GTM_ACME_REFRESH"}
KEY = {"api_key": "env:GTM_ACME_KEY"}
BASE = {"gmail": {"from": "sdr@acme.example"}, "sendgrid": {"from": "sdr@acme.example"},
        "mailgun": {"from": "sdr@acme.example", "domain": "mg.acme.example"}}  # fmt: skip
REFS = {"gmail": OAUTH, "sendgrid": KEY, "mailgun": KEY}
LIVE: dict[str, Any] = {"mode": "live", "unsubscribe": "optout@acme.example", "postal_address": "1 Main St, Springfield, IL 62701"}
EMPTY: dict[str, Any] = {f"/v3/suppression/{p}": [] for p in ("bounces", "spam_reports", "unsubscribes")}


class Fake:
    """Answers by path. A list of answers is served in turn, then an empty list."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes: dict[str, Any] = {
            "/token": (200, {"access_token": "at"}),
            "/gmail/v1/users/me/profile": (200, {"emailAddress": "sdr@acme.example"}),
            "/gmail/v1/users/me/messages/send": (200, {"id": "g-1"}),
            "/v3/scopes": (200, {"scopes": ["mail.send"]}), "/v3/mail/send": (202, b""),
            "/v3/domains/mg.acme.example": (200, {"domain": {"state": "active"}}),
            "/v3/mg.acme.example/messages": (200, {"id": "<m-1@mg.acme.example>"}), **(routes or {})}  # fmt: skip
        self.sent: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        answer = self.routes.get(urlsplit(request.url).path, (404, None))
        if isinstance(answer, list):
            answer = answer.pop(0) if answer else (200, [])
        status, body = answer
        return Response(status, {}, body if isinstance(body, bytes) else json.dumps(body).encode())

    def gets(self, path: str) -> list[dict[str, list[str]]]:
        return [parse_qs(urlsplit(r.url).query) for r in self.sent if urlsplit(r.url).path == path]


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def on(conn: sqlite3.Connection, name: str, /, *, synced: bool = True, **settings: str) -> None:
    ig.connect(conn, "acme", name, REFS[name], settings={**BASE[name], **settings})
    ok, detail = ig.test(conn, "acme", name, transport=Fake(), audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                         sleep=lambda s: None)  # fmt: skip
    assert ok, detail
    ig.enable(conn, "acme", name)
    if synced:
        with conn:
            ig._event(conn, "acme", name, "email synced")


def factory(fake: Fake) -> Any:
    def client(c: ig.Connection, **kw: Any) -> Client:
        return ig.client(c, transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                         sleep=lambda s: None, **kw)  # fmt: skip

    return client


def mailer(conn: sqlite3.Connection, fake: Fake | None = None) -> mail.Mailer:
    return mail.Mailer(conn, "acme", factory(fake or Fake()), approve=lambda a: True, env=ENV)


def addr(i: int) -> str:
    return f"p{i}@example.com"


def sent(conn: sqlite3.Connection, n: int, provider: str = "sendgrid", status: str = "sent") -> None:
    """Messages to addr(0..n-1), written straight to the log (sending 1,000 through a fake adds nothing)."""
    with conn:
        for i in range(n):
            conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, "
                         "to_domain_sha256, status, detail) VALUES ('acme', ?, ?, ?, 'live', ?, 'c', ?, '')",
                         (f"old-{status}-{i}", provider, ig._now(), mail.email_hash(addr(i)), status))  # fmt: skip


def events(conn: sqlite3.Connection, kind: str, n: int, provider: str = "sendgrid", start: int = 0) -> None:
    for i in range(start, start + n):
        assert health.record(conn, "acme", provider, kind, address=addr(i))


def paused(conn: sqlite3.Connection) -> str | None:
    return health.paused(conn, "acme")


def msg(i: int | str, to: str) -> mail.Message:
    return mail.Message(f"m{i}", to, "s", "b")


# --- before sending: per-company limit, domain blocks, fresh lists ------------------------------------------------


def test_the_per_company_limit_caps_sends_to_one_company_in_24_hours(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE, domain_daily_limit="2")
    m = mailer(conn)
    assert [m.send(msg(i, to)).status for i, to in enumerate(("a@Example.com", "b@eu.example.com"))] == ["sent"] * 2
    assert m.send(msg(3, "c@example.com")).detail == \
        "the limit for the recipient's company in the last 24 hours is spent"
    assert m.send(msg(4, "d@other.example")).status == "sent"  # another company is unaffected
    with conn:
        conn.execute("UPDATE email_sends SET at = ? WHERE message_id IN ('m0', 'm1')",
                     (health._stamp(datetime.now(UTC) - timedelta(hours=25)),))  # fmt: skip
    assert m.send(msg(5, "e@example.com")).status == "sent"  # a rolling 24 hours, not the calendar day


def test_webmail_addresses_have_no_per_company_limit(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE, domain_daily_limit="1")
    m = mailer(conn)
    assert [m.send(msg(i, f"p{i}@gmail.com")).status for i in range(3)] == ["sent"] * 3
    assert conn.execute("SELECT COUNT(*) FROM email_sends WHERE to_domain_sha256 IS NULL").fetchone()[0] == 3


def test_previews_do_not_spend_the_per_company_limit(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", domain_daily_limit="1")
    m = mailer(conn)
    assert [m.send(msg(i, addr(i))).status for i in range(3)] == ["previewed"] * 3


def test_the_default_per_company_limit_is_three(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    m = mailer(conn)
    assert [m.send(msg(i, addr(i))).status for i in range(4)] == ["sent", "sent", "sent", "skipped"]
    assert mail.DOMAIN_DAILY_LIMIT == 3


@pytest.mark.parametrize("key, value", [("daily_limit", "0"), ("daily_limit", "ten"), ("domain_daily_limit", "-1"),
                                        ("domain_daily_limit", "10001"), ("daily_limit", "٣")])  # fmt: skip
def test_limits_must_be_whole_numbers_in_range(conn: sqlite3.Connection, key: str, value: str) -> None:
    with pytest.raises(ig.IntegrationError, match=f"{key} must be a whole number"):
        ig.connect(conn, "acme", "sendgrid", KEY, settings={**BASE["sendgrid"], key: value})


def test_a_blocked_domain_and_its_subdomains_are_never_emailed(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    health.block_domain(conn, "acme", " Customer.EXAMPLE ", "customer")
    health.block_domain(conn, "acme", "customer.example")  # again: replaces, no error
    m = mailer(conn)
    for i, to in enumerate(("cfo@customer.example", "ops@eu.customer.example")):
        assert m.send(msg(i, to)).detail == "the recipient's domain is on the do-not-email list"
    assert m.send(msg(9, "a@notcustomer.example")).status == "sent"
    rows = [dict(r) for r in conn.execute("SELECT * FROM email_domain_blocks")]
    assert len(rows) == 1 and "customer" not in rows[0]["domain_sha256"] and rows[0]["reason"] == "blocked"
    assert mail.domain_hash("x@customer.example") == mail.domain_hash("customer.example") == rows[0]["domain_sha256"]


@pytest.mark.parametrize("domain", ["", "not a domain", "acme", "x@acme.example"])
def test_a_bad_domain_is_refused(conn: sqlite3.Connection, domain: str) -> None:
    with pytest.raises(mail.MailError, match="not a domain"):
        health.block_domain(conn, "acme", domain)


def test_live_sending_with_a_list_needs_a_read_in_the_last_day(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", synced=False, **LIVE)
    assert mailer(conn).send(msg(1, addr(1))).detail == \
        "the bounce lists are not read in the last 24 hours: run email-sync first"
    with conn:
        conn.execute("INSERT INTO integration_events (event_id, at, tenant, provider, event, detail) VALUES "
                     "('old', ?, 'acme', 'sendgrid', 'email synced', '')",
                     (health._stamp(datetime.now(UTC) - timedelta(hours=25)),))  # fmt: skip
    assert mailer(conn).send(msg(1, addr(1))).status == "skipped"  # a day-old read is too old
    health.sync(conn, "acme", factory(Fake(dict(EMPTY))))
    assert mailer(conn).send(msg(1, addr(1))).status == "sent"


def test_previews_need_no_read(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", synced=False)
    assert mailer(conn).send(msg(1, addr(1))).status == "previewed"


def test_live_gmail_needs_the_opt_out_mailbox_checked_in_the_last_day(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", synced=False, **LIVE)
    out = mailer(conn).send(msg(1, addr(1)))
    assert out.status == "skipped" and "opt-out mailbox is not checked" in out.detail
    with conn:
        conn.execute("INSERT INTO integration_events (event_id, at, tenant, provider, event, detail) VALUES "
                     "('old', ?, 'acme', 'gmail', 'opt-outs checked', '')",
                     (health._stamp(datetime.now(UTC) - timedelta(hours=25)),))  # fmt: skip
    assert mailer(conn).send(msg(1, addr(1))).status == "skipped"  # a day-old check is too old
    with conn:
        ig._event(conn, "acme", "gmail", mail.OPT_OUTS_CHECKED)
    assert mailer(conn).send(msg(1, addr(1))).status == "sent"


# --- events: bounces, complaints, opt-outs, replies -------------------------------------------------------------


@pytest.mark.parametrize("kind, reason", [("bounce_hard", "hard_bounce"), ("complaint", "complaint"),
                                          ("unsubscribe", "unsubscribe")])  # fmt: skip
def test_a_hard_bounce_complaint_or_opt_out_suppresses_at_once(conn: sqlite3.Connection, kind: str,
                                                               reason: str) -> None:  # fmt: skip
    on(conn, "sendgrid", **LIVE)
    assert health.record(conn, "acme", "sendgrid", kind, address="Ana@Example.com")
    row = conn.execute("SELECT * FROM email_suppressions").fetchone()
    assert row["email_sha256"] == mail.email_hash("ana@example.com") and row["reason"] == reason
    assert mailer(conn).send(msg(1, "ana@example.com")).detail == "the recipient is on the do-not-email list"


def test_the_same_event_is_taken_once_a_day(conn: sqlite3.Connection) -> None:
    at = datetime(2026, 11, 30, 9, tzinfo=UTC)
    assert health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com", at=at)
    assert not health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com",
                             at=at + timedelta(hours=5))  # fmt: skip
    assert not health.record(conn, "acme", "sendgrid", "bounce_soft", digest=mail.email_hash("a@example.com"), at=at)
    assert health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com", at=at + timedelta(days=1))
    assert conn.execute("SELECT COUNT(*) FROM email_events").fetchone()[0] == 2


def test_three_soft_bounces_in_thirty_days_suppress(conn: sqlite3.Connection) -> None:
    now = datetime.now(UTC)
    for days in (40, 2, 1):
        health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com", at=now - timedelta(days=days))
    assert conn.execute("SELECT COUNT(*) FROM email_suppressions").fetchone()[0] == 0  # the old one doesn't count
    health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com")
    assert conn.execute("SELECT reason FROM email_suppressions").fetchone()[0] == "soft_bounce"


def test_rates_count_addresses_gtm_emailed_once_each(conn: sqlite3.Connection) -> None:
    sent(conn, 4)
    sent(conn, 1, status="previewed")  # never left: not a send
    events(conn, "reply", 2)
    health.record(conn, "acme", "sendgrid", "reply", address=addr(0), at=datetime.now(UTC) - timedelta(days=1))
    events(conn, "reply", 1, start=50)  # an address GTM Stack never emailed
    h = health.health(conn, "acme")
    assert (h["sent"], h["reply"], h["reply_rate"]) == (4, 2, 0.5)
    assert conn.execute("SELECT COUNT(*) FROM email_suppressions").fetchone()[0] == 0  # a reply suppresses nothing


def test_with_no_sends_rates_are_none(conn: sqlite3.Connection) -> None:
    h = health.health(conn, "acme", days=30)
    assert h["sent"] == 0 and h["bounce_hard_rate"] is None and h["days"] == 30


def test_events_never_store_an_address(conn: sqlite3.Connection) -> None:
    health.record(conn, "acme", "sendgrid", "reply", address="secret.person@example.com")
    dump = "\n".join(conn.iterdump())
    assert "secret.person" not in dump and "example.com" not in dump


@pytest.mark.parametrize("kind, address, match", [
    ("opened", "a@example.com", "kind must be one of"),
    ("reply", "nope", "not an email address"),
    ("reply", None, "needs the address or its hash"),
])  # fmt: skip
def test_bad_events_are_refused(conn: sqlite3.Connection, kind: str, address: str | None, match: str) -> None:
    with pytest.raises(mail.MailError, match=match):
        health.record(conn, "acme", "sendgrid", kind, address=address)


# --- the pause --------------------------------------------------------------------------------------------------


def test_hard_bounces_over_two_percent_pause_all_sending(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    sent(conn, 100)
    events(conn, "bounce_hard", 2)
    assert paused(conn) is None  # exactly 2% is allowed
    events(conn, "bounce_hard", 1, start=2)
    assert paused(conn) == "3 hard bounces in 100 sends over 7 days; clean the list, then resume"
    assert mailer(conn).send(msg(1, "new@other.example")).detail.startswith("sending is paused: 3 hard bounces")
    assert any(e["event"] == "email paused" for e in ig.events(conn, "acme"))
    ig.disable(conn, "acme", "sendgrid")
    on(conn, "mailgun", **LIVE)  # another provider sends from the same domain: still paused
    assert mailer(conn).send(msg(2, "new@other.example")).detail.startswith("sending is paused")


@pytest.mark.parametrize("sends, complaints, pauses", [(1000, 1, False), (1000, 2, True), (3000, 2, False),
                                                       (3000, 4, True)])  # fmt: skip
def test_complaints_over_a_tenth_of_a_percent_pause(conn: sqlite3.Connection, sends: int, complaints: int,
                                                    pauses: bool) -> None:  # fmt: skip
    sent(conn, sends)
    events(conn, "complaint", complaints)
    assert (paused(conn) is not None) is pauses


@pytest.mark.parametrize("sends, bounces, pauses", [(10, 1, False), (10, 2, True), (49, 1, False), (50, 2, True),
                                                    (60, 1, False)])  # fmt: skip
def test_under_fifty_sends_the_rate_is_taken_over_fifty(conn: sqlite3.Connection, sends: int, bounces: int,
                                                        pauses: bool) -> None:  # fmt: skip
    sent(conn, sends)
    events(conn, "bounce_hard", bounces)
    assert (paused(conn) is not None) is pauses


def test_both_limits_at_once_name_both(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    sent(conn, 10)
    monkeypatch.setattr(health, "check", lambda *a: None)
    events(conn, "bounce_hard", 2)
    events(conn, "complaint", 2, start=2)
    monkeypatch.undo()
    assert health.check(conn, "acme", "sendgrid") == \
        "2 hard bounces and 2 spam complaints in 10 sends over 7 days; clean the list, then resume"


def test_old_events_strangers_repeats_and_untimed_entries_do_not_pause(conn: sqlite3.Connection) -> None:
    sent(conn, 10)
    old = datetime.now(UTC) - timedelta(days=8)
    for i in range(5):
        health.record(conn, "acme", "sendgrid", "bounce_hard", address=addr(i), at=old)
    events(conn, "complaint", 5, start=100)  # addresses GTM Stack never emailed
    for day in range(3):  # the same address on three days is one address
        when = datetime.now(UTC) - timedelta(days=day)
        health.record(conn, "acme", "sendgrid", "complaint", address=addr(0), at=when)
    health.record(conn, "acme", "sendgrid", "complaint", address=addr(1), cleared=True)  # a list entry with no time
    assert paused(conn) is None
    events(conn, "complaint", 1, start=2)
    assert paused(conn) is not None
    events(conn, "complaint", 1, start=3)
    assert [e["event"] for e in ig.events(conn, "acme")].count("email paused") == 1


def test_resume_needs_a_pause_and_counts_only_later_events(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    with pytest.raises(mail.MailError, match="sending is not paused"):
        health.resume(conn, "acme")
    sent(conn, 10)
    events(conn, "complaint", 2)
    assert paused(conn) is not None
    health.resume(conn, "acme")
    assert paused(conn) is None
    assert mailer(conn).send(msg(1, "new@other.example")).status == "sent"
    # a complaint dated before the resume, read from a list only now, was part of what the person dealt with
    health.record(conn, "acme", "sendgrid", "complaint", address=addr(2), at=datetime.now(UTC) - timedelta(hours=2))
    health.record(conn, "acme", "sendgrid", "complaint", address=addr(3))
    assert paused(conn) is None
    health.record(conn, "acme", "sendgrid", "complaint", address=addr(4))
    assert paused(conn) is not None


# --- reading the provider's lists -------------------------------------------------------------------------------


def stamp(days: int) -> int:
    return int((datetime.now(UTC) - timedelta(days=days)).timestamp())


def test_sendgrid_lists_are_read_page_by_page_and_only_once(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(health, "PAGE", 2)
    on(conn, "sendgrid", **LIVE)
    bounced = stamp(1)  # read once: SendGrid gives the same time for the same bounce every time
    fake = Fake({
        "/v3/suppression/bounces": [(200, [{"email": "a@x.example", "created": bounced}, {"email": "b@x.example",
                                                                                         "created": stamp(400)}]),
                                    (200, [{"email": "not-an-address", "created": 1}, "junk", {"email": 7}])],
        "/v3/suppression/spam_reports": [(200, {"unexpected": "shape"})],
        "/v3/suppression/unsubscribes": [(200, [{"email": "c@x.example", "created": "?"}])],
    })  # fmt: skip
    out = health.sync(conn, "acme", factory(fake))
    assert out == {"bounce_hard": 2, "complaint": 0, "unsubscribe": 1}
    assert [q["offset"] for q in fake.gets("/v3/suppression/bounces")] == [["0"], ["2"], ["4"]]  # a full page: again
    assert all(r.method == "GET" for r in fake.sent if "/suppression/" in r.url)
    rows = {r["to_sha256"]: dict(r) for r in conn.execute("SELECT * FROM email_events")}
    assert rows[mail.email_hash("b@x.example")]["at"] < health._stamp(datetime.now(UTC) - timedelta(days=300))
    assert rows[mail.email_hash("c@x.example")]["cleared"] == 1  # no usable time: suppressed, never counted for a pause
    assert conn.execute("SELECT COUNT(*) FROM email_suppressions").fetchone()[0] == 3
    assert ig.events(conn, "acme")[-1]["event"] == "email synced"
    again = Fake({**EMPTY, "/v3/suppression/bounces": [(200, [{"email": "a@x.example", "created": bounced}])]})
    assert health.sync(conn, "acme", factory(again))["bounce_hard"] == 0


def test_mailgun_lists_follow_the_next_page_of_the_same_list(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(health, "PAGE", 1)
    on(conn, "mailgun", **LIVE)
    nxt = "https://api.mailgun.net/v3/mg.acme.example/bounces?page=next&address=a%40x.example&limit=1"
    fake = Fake({
        "/v3/mg.acme.example/bounces": [
            (200, {"items": [{"address": "a@x.example", "created_at": "Fri, 21 Nov 2026 11:02:55 UTC"}],
                   "paging": {"next": nxt}}),
            (200, {"items": [{"address": "b@x.example", "created_at": "not a date"}], "paging": {}}),
        ],
        "/v3/mg.acme.example/complaints": [(200, {"items": "nope"})],
        "/v3/mg.acme.example/unsubscribes": [(200, [])],
    })  # fmt: skip
    assert health.sync(conn, "acme", factory(fake))["bounce_hard"] == 2
    assert fake.gets("/v3/mg.acme.example/bounces")[1] == {"page": ["next"], "address": ["a@x.example"], "limit": ["1"]}
    away = (200, {"items": [{"address": "c@x.example"}], "paging": {"next": "https://api.mailgun.net/v3/x/events"}})
    with pytest.raises(mail.MailError, match="next page of bounces points somewhere else"):
        health.sync(conn, "acme", factory(Fake({"/v3/mg.acme.example/bounces": [away]})))


def test_the_guard_lets_the_list_reads_reach_only_their_own_paths(conn: sqlite3.Connection) -> None:
    on(conn, "mailgun", **LIVE)
    client = factory(Fake())(ig.get(conn, "acme", "mailgun"))
    for path in ("/v3/mg.acme.example/events", "/v3/domains/mg.acme.example/credentials", "/v3/other.example/bounces"):
        with pytest.raises(guard.GuardRefused) as err:
            client.call("bounces", "GET", path)
        assert err.value.result.rule_id == "GG7"
    policy = ig.REGISTRY["mailgun"].policy()  # no settings: the {domain} stays unfilled, so nothing matches it
    assert policy.targets["mailgun.bounces"] == "https://api.mailgun.net/v3/{domain}/bounces"
    assert ig.REGISTRY["sendgrid"].policy().targets["sendgrid.complaints"] == \
        "https://api.sendgrid.com/v3/suppression/spam_reports"


def test_a_list_too_long_to_read_keeps_live_sending_off(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    """Whoever is past the end asked to stop too, so a list read in part is not a list read."""
    monkeypatch.setattr(health, "PAGE", 1)
    monkeypatch.setattr(health, "MAX_PAGES", 1)
    on(conn, "sendgrid", **LIVE)  # and read whole earlier today: that no longer counts
    fake = Fake({p: [(200, [{"email": f"a{n}@x.example", "created": 1}])] for n, p in enumerate(EMPTY)})
    with pytest.raises(mail.MailError, match="bounces and complaints and unsubscribes list has over 1 entries and was not read"):
        health.sync(conn, "acme", factory(fake))
    assert "do-not-email" in mailer(conn, fake).send(mail.Message("m0", "a2@x.example", "s", "b")).detail  # taken anyway
    out = mailer(conn, fake).send(mail.Message("m1", "b@example.com", "s", "b"))
    assert "bounce lists are not read" in out.detail
    ig.disable(conn, "acme", "sendgrid")
    on(conn, "mailgun", **LIVE)
    fake = Fake({f"/v3/mg.acme.example/{n}": [(200, {
        "items": [{"address": "c@x.example", "created_at": ""}],
        "paging": {"next": f"https://api.mailgun.net/v3/mg.acme.example/{n}?page=next"}})] for _, n in health.LISTS})
    with pytest.raises(mail.MailError, match="not read to its end"):
        health.sync(conn, "acme", factory(fake))
    assert len(fake.sent) == 3  # every list is read, one page of each


@pytest.mark.parametrize("then", [(500, {}), (403, {}), (200, "not json")])
def test_a_list_cut_short_stops_sending_whatever_goes_wrong_after_it(
    then: tuple[int, Any], conn: sqlite3.Connection, monkeypatch: Any
) -> None:
    monkeypatch.setattr(health, "PAGE", 1)
    monkeypatch.setattr(health, "MAX_PAGES", 1)
    on(conn, "sendgrid", **LIVE)  # read whole earlier today
    bounces, complaints, _ = EMPTY
    fake = Fake({bounces: [(200, [{"email": "a@x.example", "created": 1}])], complaints: [then] * 9})
    with pytest.raises((mail.MailError, ValueError)):
        health.sync(conn, "acme", factory(fake))
    assert "bounce lists are not read" in str(mailer(conn, fake).stopped())


def test_a_list_read_whole_again_turns_sending_back_on(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    on(conn, "sendgrid", **LIVE)
    with conn:
        ig.log_event(conn, "acme", "sendgrid", mail.CUT_SHORT)
    assert "bounce lists are not read" in str(mailer(conn, Fake({})).stopped())
    health.sync(conn, "acme", factory(Fake({p: [] for p in EMPTY})))
    assert mailer(conn, Fake({})).stopped() is None


def test_odd_mailgun_pages_end_the_list(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(health, "PAGE", 2)
    on(conn, "mailgun", **LIVE)
    fake = Fake({"/v3/mg.acme.example/bounces": [(200, {"items": ["junk", {"address": 5}], "paging": "odd"})],
                 "/v3/mg.acme.example/complaints": [], "/v3/mg.acme.example/unsubscribes": []})
    assert health.sync(conn, "acme", factory(fake)) == {"bounce_hard": 0, "complaint": 0, "unsubscribe": 0}


@pytest.mark.parametrize("status, hint", [(403, "needs read access to suppressions"), (500, "")])
def test_a_failed_read_names_the_cause_and_is_not_a_sync(conn: sqlite3.Connection, status: int, hint: str) -> None:
    on(conn, "sendgrid", synced=False, **LIVE)
    fake = Fake({"/v3/suppression/bounces": (status, {})})
    with pytest.raises(mail.MailError, match=f"HTTP {status}\\)" + (f": the key {hint}" if hint else "$")):
        health.sync(conn, "acme", factory(fake))
    assert all(e["event"] != "email synced" for e in ig.events(conn, "acme"))


def test_sync_needs_a_provider_with_a_list(conn: sqlite3.Connection) -> None:
    with pytest.raises(mail.MailError, match="no email provider is on"):
        health.sync(conn, "acme", factory(Fake()))
    on(conn, "gmail")
    with pytest.raises(mail.MailError, match="gmail has no bounce list to read"):
        health.sync(conn, "acme", factory(Fake()))


@pytest.mark.parametrize("created, want", [
    ("1764547200", datetime(2025, 12, 1, tzinfo=UTC)),
    ("Mon, 01 Dec 2025 00:00:00 -0000", datetime(2025, 12, 1, tzinfo=UTC)),
    ("Mon, 01 Dec 2025 02:00:00 +0200", datetime(2025, 12, 1, tzinfo=UTC)),
    ("", None), ("soon", None), ("9" * 30, None),
])  # fmt: skip
def test_list_times_are_read_or_left_out(created: str, want: datetime | None) -> None:
    assert health._when(created) == want


# --- command line -------------------------------------------------------------------------------------------------


def test_command_line_protection(tmp_path: Any) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()

    def run(*args: str, fake: Fake | None = None) -> int:
        return cli.run(["--db", db, "--tenant", "acme", *args], transport=fake or Fake(), env=ENV, say=out.append)

    assert run("block-domain", "customer.example") == 0
    assert out[-1] == "domain and its subdomains added to the do-not-email list"
    assert run("email-sync") == 1 and out[-1] == "refused: no email provider is on"
    assert run("block-domain", "bad") == 1 and out[-1] == "refused: not a domain, such as acme.example"
    assert run("email-health") == 0
    assert out[-2:] == [
        "last 7 days: 0 sent; bounce_hard 0, bounce_soft 0, complaint 0, unsubscribe 0, reply 0",
        "last 30 days: 0 sent; bounce_hard 0, bounce_soft 0, complaint 0, unsubscribe 0, reply 0"]
    c = warehouse.connect(db)
    on(c, "sendgrid", **LIVE)
    sent(c, 10)
    c.close()
    assert run("email-event", "reply", addr(0)) == 0 and out[-1] == "reply recorded"
    assert run("email-event", "reply", addr(0)) == 0 and out[-1] == "reply was already recorded today"
    assert run("email-event", "complaint", addr(1)) == 0
    assert run("email-event", "complaint", addr(2)) == 0
    assert out[-1].startswith("sending is paused: 2 spam complaints in 10 sends")
    assert run("email-health") == 0 and "complaint 2 (20.00%), unsubscribe 0 (0.00%), reply 1 (10.00%)" in out[-3]
    assert run("resume") == 0 and out[-1] == "sending resumed"
    assert run("resume") == 1 and out[-1] == "refused: sending is not paused"
    fake = Fake({**EMPTY, "/v3/suppression/bounces": [(200, [{"email": "d@x.example", "created": stamp(1)}])]})
    assert run("email-sync", fake=fake) == 0
    assert out[-1] == "sendgrid: 1 new bounce_hard, 0 new complaint, 0 new unsubscribe"
    assert run("opt-outs-checked") == 0
    assert out[-1] == "sendgrid: opt-out mailbox marked checked; live sending may run for the next 24 hours"
    with pytest.raises(SystemExit):
        run("email-event", "opened", "a@example.com")
