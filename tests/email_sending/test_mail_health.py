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

ENV = {"GTM_ACME_ID": "cid", "GTM_ACME_SECRET": "csecret", "GTM_ACME_REFRESH": "rtok", "GTM_ACME_KEY": "k-value"}
OAUTH = {"client_id": "env:GTM_ACME_ID", "client_secret": "env:GTM_ACME_SECRET", "refresh_token": "env:GTM_ACME_REFRESH"}
KEY = {"api_key": "env:GTM_ACME_KEY"}
BASE = {"gmail": {"from": "sdr@acme.com"}, "sendgrid": {"from": "sdr@acme.com"},
        "mailgun": {"from": "sdr@acme.com", "domain": "mg.acme.com"}}  # fmt: skip
REFS = {"gmail": OAUTH, "sendgrid": KEY, "mailgun": KEY}
LIVE = {"mode": "live", "unsubscribe": "optout@acme.com", "postal_address": "1 Main St, Springfield, IL 62701"}


class Fake:
    """Answers by path and query, so paging can be checked. A list of answers is served in turn."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes: dict[str, Any] = {
            "/token": (200, {"access_token": "at"}),
            "/gmail/v1/users/me/profile": (200, {"emailAddress": "sdr@acme.com"}),
            "/gmail/v1/users/me/messages/send": (200, {"id": "g-1"}),
            "/v3/scopes": (200, {"scopes": ["mail.send"]}), "/v3/mail/send": (202, b""),
            "/v3/domains/mg.acme.com": (200, {"domain": {"state": "active"}}),
            "/v3/mg.acme.com/messages": (200, {"id": "<m-1@mg.acme.com>"}), **(routes or {})}  # fmt: skip
        self.sent: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        parts = urlsplit(request.url)
        answer = self.routes.get(parts.path, (404, None))
        if isinstance(answer, list):
            answer = answer.pop(0) if answer else (200, [])
        status, body = answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return Response(status, {}, raw)

    def gets(self, path: str) -> list[dict[str, list[str]]]:
        return [parse_qs(urlsplit(r.url).query) for r in self.sent if urlsplit(r.url).path == path]


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def on(conn: sqlite3.Connection, name: str, /, **settings: str) -> None:
    ig.connect(conn, "acme", name, REFS[name], settings={**BASE[name], **settings})
    ok, detail = ig.test(conn, "acme", name, transport=Fake(), audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                         sleep=lambda s: None)  # fmt: skip
    assert ok, detail
    ig.enable(conn, "acme", name)


def factory(fake: Fake) -> Any:
    def client(c: ig.Connection, **kw: Any) -> Client:
        return ig.client(c, transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                         sleep=lambda s: None, **kw)  # fmt: skip

    return client


def mailer(conn: sqlite3.Connection, fake: Fake | None = None) -> mail.Mailer:
    return mail.Mailer(conn, "acme", factory(fake or Fake()), approve=lambda a: True)


def sent(conn: sqlite3.Connection, n: int, provider: str = "sendgrid", status: str = "sent") -> None:
    """n messages handled today, written straight to the log (sending 50 through a fake adds nothing)."""
    now = ig._now()
    with conn:
        for i in range(n):
            conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, "
                         "to_domain_sha256, status, detail) VALUES ('acme', ?, ?, ?, 'live', 'h', 'd', ?, '')",
                         (f"old-{provider}-{i}", provider, now, status))  # fmt: skip


def events(conn: sqlite3.Connection, kind: str, n: int, provider: str = "sendgrid", start: int = 0) -> None:
    for i in range(start, start + n):
        assert health.record(conn, "acme", provider, kind, address=f"p{i}@example.com")


def paused(conn: sqlite3.Connection, provider: str = "sendgrid") -> str | None:
    row = conn.execute("SELECT reason FROM email_pauses WHERE tenant = 'acme' AND provider = ?", (provider,)).fetchone()
    return None if row is None else str(row["reason"])


# --- before sending: per-company limit and domain blocks -------------------------------------------------------


def test_the_per_company_limit_caps_sends_to_one_domain_each_day(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE, domain_daily_limit="2")
    m = mailer(conn)
    assert [m.send(mail.Message(f"m{i}", f"p{i}@Example.com", "s", "b")).status for i in range(2)] == ["sent"] * 2
    assert m.send(mail.Message("m3", "p3@example.com", "s", "b")).detail == \
        "today's limit for the recipient's company is spent"
    assert m.send(mail.Message("m4", "p4@other.com", "s", "b")).status == "sent"  # another company is unaffected


def test_previews_do_not_spend_the_per_company_limit(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", domain_daily_limit="1")
    m = mailer(conn)
    assert [m.send(mail.Message(f"m{i}", f"p{i}@example.com", "s", "b")).status for i in range(3)] == \
        ["previewed"] * 3


def test_the_default_per_company_limit_is_three(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    m = mailer(conn)
    out = [m.send(mail.Message(f"m{i}", f"p{i}@example.com", "s", "b")).status for i in range(4)]
    assert out == ["sent", "sent", "sent", "skipped"] and mail.DOMAIN_DAILY_LIMIT == 3


@pytest.mark.parametrize("key, value", [("daily_limit", "0"), ("daily_limit", "ten"), ("domain_daily_limit", "-1"),
                                        ("domain_daily_limit", "10001"), ("daily_limit", "٣")])  # fmt: skip
def test_limits_must_be_whole_numbers_in_range(conn: sqlite3.Connection, key: str, value: str) -> None:
    with pytest.raises(ig.IntegrationError, match=f"{key} must be a whole number"):
        ig.connect(conn, "acme", "sendgrid", KEY, settings={**BASE["sendgrid"], key: value})


def test_a_blocked_domain_is_never_emailed_and_is_kept_as_a_hash(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    health.block_domain(conn, "acme", " Customer.COM ", "customer")
    health.block_domain(conn, "acme", "customer.com")  # again: replaces, no error
    out = mailer(conn).send(mail.Message("m1", "cfo@customer.com", "s", "b"))
    assert (out.status, out.detail) == ("skipped", "the recipient's domain is on the do-not-email list")
    rows = [dict(r) for r in conn.execute("SELECT * FROM email_domain_blocks")]
    assert len(rows) == 1 and "customer" not in rows[0]["domain_sha256"] and rows[0]["reason"] == "blocked"
    assert mail.domain_hash("x@customer.com") == mail.domain_hash("customer.com") == rows[0]["domain_sha256"]


@pytest.mark.parametrize("domain", ["", "not a domain", "acme", "x@acme.com"])
def test_a_bad_domain_is_refused(conn: sqlite3.Connection, domain: str) -> None:
    with pytest.raises(mail.MailError, match="not a domain"):
        health.block_domain(conn, "acme", domain)


# --- events: bounces, complaints, opt-outs, replies -------------------------------------------------------------


@pytest.mark.parametrize("kind, reason", [("bounce_hard", "bounced"), ("complaint", "complained"),
                                          ("unsubscribe", "unsubscribed")])  # fmt: skip
def test_a_hard_bounce_complaint_or_opt_out_suppresses_at_once(conn: sqlite3.Connection, kind: str,
                                                               reason: str) -> None:  # fmt: skip
    on(conn, "sendgrid", **LIVE)
    assert health.record(conn, "acme", "sendgrid", kind, address="Ana@Example.com")
    row = conn.execute("SELECT * FROM email_suppressions").fetchone()
    assert row["email_sha256"] == mail.email_hash("ana@example.com") and row["reason"] == reason
    assert mailer(conn).send(mail.Message("m1", "ana@example.com", "s", "b")).detail == \
        "the recipient is on the do-not-email list"


def test_the_same_event_is_taken_once(conn: sqlite3.Connection) -> None:
    at = datetime(2026, 11, 30, tzinfo=UTC)
    assert health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com", at=at)
    assert not health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com", at=at)
    assert not health.record(conn, "acme", "sendgrid", "bounce_soft", digest=mail.email_hash("a@example.com"), at=at)
    assert conn.execute("SELECT COUNT(*) FROM email_events").fetchone()[0] == 1


def test_three_soft_bounces_in_thirty_days_suppress(conn: sqlite3.Connection) -> None:
    now = datetime.now(UTC)
    health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com", at=now - timedelta(days=40))
    for days in (2, 1):
        health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com", at=now - timedelta(days=days))
    assert conn.execute("SELECT COUNT(*) FROM email_suppressions").fetchone()[0] == 0  # the old one doesn't count
    health.record(conn, "acme", "sendgrid", "bounce_soft", address="a@example.com")
    assert conn.execute("SELECT reason FROM email_suppressions").fetchone()[0] == "bounced (soft, repeated)"


def test_a_reply_is_counted_and_suppresses_nothing(conn: sqlite3.Connection) -> None:
    sent(conn, 4)
    health.record(conn, "acme", "sendgrid", "reply", address="a@example.com")
    h = health.health(conn, "acme", "sendgrid")
    assert (h["sent"], h["reply"], h["reply_rate"]) == (4, 1, 0.25)
    assert conn.execute("SELECT COUNT(*) FROM email_suppressions").fetchone()[0] == 0


def test_with_no_sends_rates_are_none(conn: sqlite3.Connection) -> None:
    h = health.health(conn, "acme", "sendgrid", days=30)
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


def test_bounces_over_two_percent_pause_the_sender(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    sent(conn, 100)
    events(conn, "bounce_hard", 2)
    assert paused(conn) is None  # exactly 2% is allowed
    events(conn, "bounce_hard", 3, start=2)  # the third pauses; the rest are still taken
    assert paused(conn) == "3 hard bounces in 100 sends over 7 days; clean the list, then resume"
    out = mailer(conn).send(mail.Message("m1", "new@other.com", "s", "b"))
    assert out.detail.startswith("sending is paused: 3 hard bounces")
    assert any(e["event"] == "email paused" for e in ig.events(conn, "acme"))


def test_complaints_over_a_tenth_of_a_percent_pause(conn: sqlite3.Connection) -> None:
    sent(conn, 1000)
    events(conn, "complaint", 1)
    assert paused(conn) is None
    events(conn, "complaint", 1, start=1)
    assert paused(conn) == "2 spam complaints in 1000 sends over 7 days; clean the list, then resume"


@pytest.mark.parametrize("kind, n", [("bounce_hard", 5), ("complaint", 2)])
def test_under_fifty_sends_a_count_pauses(conn: sqlite3.Connection, kind: str, n: int) -> None:
    sent(conn, 10)
    events(conn, kind, n - 1)
    assert paused(conn) is None
    health.record(conn, "acme", "sendgrid", kind, address="last@example.com")
    assert paused(conn) is not None


def test_a_pause_is_recorded_once_and_old_events_and_other_senders_do_not_count(conn: sqlite3.Connection) -> None:
    sent(conn, 10)
    old = datetime.now(UTC) - timedelta(days=8)
    for i in range(5):
        health.record(conn, "acme", "sendgrid", "bounce_hard", address=f"o{i}@example.com", at=old)
    events(conn, "complaint", 2, provider="mailgun")
    assert paused(conn) is None
    assert paused(conn, "mailgun") is not None  # mailgun's own complaints pause mailgun only
    events(conn, "complaint", 3, start=10)
    assert paused(conn) is not None
    assert [(e["provider"], e["event"]) for e in ig.events(conn, "acme")].count(("sendgrid", "email paused")) == 1


def test_resume_needs_a_pause_and_counts_only_later_events(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    with pytest.raises(mail.MailError, match="is not paused"):
        health.resume(conn, "acme", "sendgrid")
    sent(conn, 10)
    events(conn, "complaint", 2)
    assert paused(conn) is not None
    health.resume(conn, "acme", "sendgrid")
    assert paused(conn) is None
    assert mailer(conn).send(mail.Message("m1", "new@other.com", "s", "b")).status == "sent"
    health.record(conn, "acme", "sendgrid", "complaint", address="later@example.com")
    assert paused(conn) is None  # one complaint since the resume
    health.record(conn, "acme", "sendgrid", "complaint", address="later2@example.com")
    assert paused(conn) is not None


# --- reading the provider's suppression lists -------------------------------------------------------------------


def stamp(days: int) -> int:
    return int((datetime.now(UTC) - timedelta(days=days)).timestamp())


def test_sendgrid_lists_are_read_page_by_page_and_only_once(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(health, "PAGE", 2)
    on(conn, "sendgrid", **LIVE)
    fake = Fake({
        "/v3/suppression/bounces": [(200, [{"email": "a@x.com", "created": stamp(1)}, {"email": "b@x.com",
                                                                                         "created": stamp(400)}]),
                                    (200, [{"email": "not-an-address", "created": 1}, "junk", {"email": 7}])],
        "/v3/suppression/spam_reports": [(200, {"unexpected": "shape"})],
        "/v3/suppression/unsubscribes": [(200, [{"email": "c@x.com", "created": stamp(2)}])],
    })  # fmt: skip
    assert health.sync(conn, "acme", factory(fake)) == {"bounce_hard": 2, "complaint": 0, "unsubscribe": 1}
    assert [q["offset"] for q in fake.gets("/v3/suppression/bounces")] == [["0"], ["2"], ["4"]]  # a full page: ask again
    assert all(r.method == "GET" for r in fake.sent if "/suppression/" in r.url)
    old = conn.execute("SELECT at FROM email_events WHERE event_id LIKE '%' || ? || '%'",
                       (mail.email_hash("b@x.com"),)).fetchone()["at"]  # fmt: skip
    assert old < health._stamp(datetime.now(UTC) - timedelta(days=300))  # the entry keeps its own time
    assert conn.execute("SELECT COUNT(*) FROM email_suppressions").fetchone()[0] == 3
    again = Fake({"/v3/suppression/bounces": [(200, [{"email": "a@x.com", "created": stamp(1)}])],
                  "/v3/suppression/spam_reports": [], "/v3/suppression/unsubscribes": []})
    assert health.sync(conn, "acme", factory(again)) == {"bounce_hard": 0, "complaint": 0, "unsubscribe": 0}


def test_mailgun_lists_follow_the_next_page(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(health, "PAGE", 1)
    on(conn, "mailgun", **LIVE)
    nxt = "https://api.mailgun.net/v3/mg.acme.com/bounces?page=next&address=a%40x.com&limit=1"
    fake = Fake({
        "/v3/mg.acme.com/bounces": [
            (200, {"items": [{"address": "a@x.com", "created_at": "Fri, 21 Nov 2026 11:02:55 UTC"}],
                   "paging": {"next": nxt}}),
            (200, {"items": [{"address": "b@x.com", "created_at": "not a date"}], "paging": {}}),
        ],
        "/v3/mg.acme.com/complaints": [(200, {"items": "nope"})],
        "/v3/mg.acme.com/unsubscribes": [(200, [])],
    })  # fmt: skip
    assert health.sync(conn, "acme", factory(fake)) == {"bounce_hard": 2, "complaint": 0, "unsubscribe": 0}
    assert fake.gets("/v3/mg.acme.com/bounces")[1] == {"page": ["next"], "address": ["a@x.com"], "limit": ["1"]}


def test_each_list_stops_at_the_page_cap(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(health, "PAGE", 1)
    monkeypatch.setattr(health, "MAX_PAGES", 1)
    on(conn, "sendgrid", **LIVE)
    full = [(200, [{"email": "a@x.com", "created": 1}]), (200, [{"email": "b@x.com", "created": 1}])]
    fake = Fake({p: list(full) for _, p in health.SENDGRID})
    assert health.sync(conn, "acme", factory(fake)) == {"bounce_hard": 1, "complaint": 1, "unsubscribe": 1}
    ig.disable(conn, "acme", "sendgrid")
    on(conn, "mailgun", **LIVE)
    nxt = "https://api.mailgun.net/v3/mg.acme.com/x?page=next"
    page = (200, {"items": [{"address": "c@x.com", "created_at": ""}], "paging": {"next": nxt}})
    fake = Fake({f"/v3/mg.acme.com/{n}": [page, page] for _, n in health.MAILGUN})
    assert health.sync(conn, "acme", factory(fake)) == {"bounce_hard": 1, "complaint": 1, "unsubscribe": 1}
    assert len(fake.sent) == 3  # one page per list, though each said there was more


def test_odd_mailgun_pages_end_the_list(conn: sqlite3.Connection, monkeypatch: Any) -> None:
    monkeypatch.setattr(health, "PAGE", 2)
    on(conn, "mailgun", **LIVE)
    fake = Fake({"/v3/mg.acme.com/bounces": [(200, {"items": ["junk", {"address": 5}], "paging": "odd"})],
                 "/v3/mg.acme.com/complaints": [], "/v3/mg.acme.com/unsubscribes": []})  # fmt: skip
    assert health.sync(conn, "acme", factory(fake)) == {"bounce_hard": 0, "complaint": 0, "unsubscribe": 0}


@pytest.mark.parametrize("status, hint", [(403, "needs read access to suppressions"), (500, "")])
def test_a_failed_read_names_the_cause(conn: sqlite3.Connection, status: int, hint: str) -> None:
    on(conn, "sendgrid", **LIVE)
    fake = Fake({"/v3/suppression/bounces": (status, {})})
    with pytest.raises(mail.MailError, match=f"HTTP {status}\\)" + (f": the key {hint}" if hint else "$")):
        health.sync(conn, "acme", factory(fake))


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

    assert run("block-domain", "customer.com") == 0 and out[-1] == "domain added to the do-not-email list"
    assert run("email-health") == 1 and out[-1] == "refused: no email provider is on"
    assert run("block-domain", "bad") == 1 and out[-1] == "refused: not a domain, such as acme.com"
    c = warehouse.connect(db)
    on(c, "sendgrid", **LIVE)
    c.close()
    assert run("email-health") == 0
    assert out[-2:] == [
        "sendgrid, last 7 days: 0 sent; bounce_hard 0, bounce_soft 0, complaint 0, unsubscribe 0, reply 0",
        "sendgrid, last 30 days: 0 sent; bounce_hard 0, bounce_soft 0, complaint 0, unsubscribe 0, reply 0"]
    c = warehouse.connect(db)
    sent(c, 10)
    c.close()
    assert run("email-event", "reply", "a@example.com") == 0 and out[-1] == "reply recorded"
    assert run("email-event", "complaint", "b@example.com") == 0
    assert run("email-event", "complaint", "c@example.com") == 0
    assert out[-1].startswith("sendgrid is paused: 2 spam complaints in 10 sends")
    assert run("email-health") == 0 and "complaint 2 (20.0%), unsubscribe 0 (0.0%), reply 1 (10.0%)" in out[-3]
    assert run("resume") == 0 and out[-1] == "sendgrid: sending resumed"
    assert run("resume") == 1 and out[-1] == "refused: sendgrid is not paused"
    fake = Fake({"/v3/suppression/bounces": [(200, [{"email": "d@x.com", "created": stamp(1)}])],
                 "/v3/suppression/spam_reports": [], "/v3/suppression/unsubscribes": []})
    assert run("email-sync", fake=fake) == 0 and out[-1] == "sendgrid: 1 new bounce_hard, 0 new complaint, " \
        "0 new unsubscribe"
    with pytest.raises(SystemExit):
        run("email-event", "opened", "a@example.com")


def test_a_duplicate_event_on_the_command_line_says_so(tmp_path: Any, monkeypatch: Any) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()
    c = warehouse.connect(db)
    warehouse.migrate(c)
    on(c, "sendgrid")
    c.close()
    monkeypatch.setattr(health, "record", lambda *a, **k: False)
    assert cli.run(["--db", db, "--tenant", "acme", "email-event", "reply", "a@x.com"], say=out.append) == 0
    assert out[-1] == "reply was already recorded"
