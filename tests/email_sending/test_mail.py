import base64
import email
import html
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

ENV = {"GTM_ACME_ID": "cid", "GTM_ACME_SECRET": "csecret", "GTM_ACME_REFRESH": "rtok", "GTM_ACME_KEY": "k-value",
       "GTM_SENDING_MODE": "live"}
OAUTH = {"client_id": "env:GTM_ACME_ID", "client_secret": "env:GTM_ACME_SECRET", "refresh_token": "env:GTM_ACME_REFRESH"}
KEY = {"api_key": "env:GTM_ACME_KEY"}
FOOT = {"unsubscribe": "optout@acme.example", "postal_address": "1 Main St, Springfield, IL 62701"}
LIVE = {"mode": "live", **FOOT}
DRAFT = {"mode": "draft", **FOOT}
BASE = {"gmail": {"from": "sdr@acme.example"}, "outlook_mail": {"from": "sdr@acme.example", "directory_id": "dir-1"},
        "sendgrid": {"from": "sdr@acme.example"}, "mailgun": {"from": "sdr@acme.example", "domain": "mg.acme.example"}}  # fmt: skip
SIGNATURE = {"from_name": "Ana & Co", "signature_role": "Founder, <Acme>", "signature_website": "acme.example",
             "signature_logo": "https://acme.example/logo.png"}  # fmt: skip
SIGNED = {"from": "sdr@acme.example", **SIGNATURE}
REFS = {"gmail": OAUTH, "outlook_mail": OAUTH, "sendgrid": KEY, "mailgun": KEY}
MSG = mail.Message("acc-1.con-1.0", "Prospect@Example.com", "Quick idea for Alder", "Hi Ana,\nShort note.")


class Fake:
    def __init__(self, routes: dict[str, tuple[int, Any]] | None = None) -> None:
        self.routes = {
            "/token": (200, {"access_token": "at"}), "/dir-1/oauth2/v2.0/token": (200, {"access_token": "at"}),
            "/gmail/v1/users/me/profile": (200, {"emailAddress": "SDR@acme.example"}),
            "/gmail/v1/users/me/messages/send": (200, {"id": "g-1"}), "/gmail/v1/users/me/drafts": (200, {"id": "d-1"}),
            "/v1.0/me": (200, {"mail": "sdr@acme.example", "userPrincipalName": "sdr@acme.example"}),
            "/v1.0/me/sendMail": (202, b""), "/v1.0/me/messages": (201, {"id": "o-1"}),
            "/v3/scopes": (200, {"scopes": ["mail.send"]}), "/v3/mail/send": (202, b""),
            "/v3/domains/mg.acme.example": (200, {"domain": {"state": "active"}}),
            "/v3/mg.acme.example/messages": (200, {"id": "<m-1@mg.acme.example>"}), **(routes or {})}  # fmt: skip
        self.sent: list[Request] = []

    def send(self, request: Request, timeout: float) -> Response:
        self.sent.append(request)
        status, body = self.routes.get(urlsplit(request.url).path, (404, None))
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers = {"X-Message-Id": "sg-1"} if request.url.endswith("/v3/mail/send") else {}
        return Response(status, headers, raw)

    def writes(self) -> list[Request]:
        return [r for r in self.sent if r.method == "POST" and not r.url.endswith("token")]


@pytest.fixture
def conn() -> Iterator[sqlite3.Connection]:
    c = warehouse.connect(":memory:")
    warehouse.migrate(c)
    yield c
    c.close()


def on(conn: sqlite3.Connection, name: str, fake: Fake | None = None, /, **settings: str) -> None:
    ig.connect(conn, "acme", name, REFS[name], settings={**BASE[name], **settings})
    ok, detail = ig.test(conn, "acme", name, transport=fake or Fake(), audit=guard.ListAudit(), monitor=Monitor(),
                         env=ENV, sleep=lambda s: None)  # fmt: skip
    assert ok, detail
    ig.enable(conn, "acme", name)
    with conn:  # live sending needs the bounce lists read, or the opt-out mailbox checked, in the last day
        ig._event(conn, "acme", name, "email synced" if name in mail.LISTS else mail.OPT_OUTS_CHECKED)


def mailer(conn: sqlite3.Connection, fake: Fake, *, yes: bool = True) -> mail.Mailer:
    def client(c: ig.Connection, **kw: Any) -> Client:
        return ig.client(c, transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV,
                         sleep=lambda s: None, **kw)  # fmt: skip

    return mail.Mailer(conn, "acme", client, approve=(lambda a: True) if yes else None, env=ENV)


# --- connect and test -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name, settings, reason", [
    ("gmail", {"from": "not-an-address"}, "from must be"),
    ("gmail", {"from": "a@acme.example", "mode": "loud"}, "mode must be"),
    ("sendgrid", {"from": "a@acme.example", "mode": "draft"}, "preview, live"),
    ("gmail", {"from": "a@acme.example", "mode": "live", "postal_address": "1 Main St, Springfield"}, "unsubscribe"),
    ("gmail", {"from": "a@acme.example", "mode": "live", "unsubscribe": "o@acme.example"}, "postal_address"),
    ("gmail", {"from": "a@acme.example", "from_name": "Ana\r\nBcc: x@y.example"}, "one line"),
    ("mailgun", {"from": "a@acme.example", "domain": "bad domain"}, "sending domain"),
    ("mailgun", {"from": "a@acme.example", "domain": "mg.acme.example", "region": "asia"}, "us or eu"),
    ("gmail", {"from": "a@acme.example", "signature_role": "Founder, Acme"}, "signature_role needs from_name"),
    ("gmail", {**SIGNED, "from_name": " "}, "needs from_name"),
    ("gmail", {**SIGNED, "from_name": "Ana\u2028Diaz"}, "needs from_name.*on one line"),
    ("gmail", {**SIGNED, "signature_website": "-.-"}, "without https://"),
    ("sendgrid", {**SIGNED, "signature_role": " "}, "one line of 1 to 100"),
    ("gmail", {**SIGNED, "signature_role": "x" * 101}, "one line of 1 to 100"),
    ("gmail", {**SIGNED, "signature_role": "Founder\nBcc: x@y.example"}, "one line of 1 to 100"),
    ("gmail", {**SIGNED, "signature_role": "Founder\u2028Acme"}, "one line of 1 to 100"),
    ("gmail", {**SIGNED, "signature_website": ""}, "without https://"),
    ("gmail", {**SIGNED, "signature_website": "https://acme.example"}, "without https://"),
    ("gmail", {**SIGNED, "signature_website": 'acme.example/" onclick="x'}, "without https://"),
    ("gmail", {**SIGNED, "signature_website": "acme.example\n"}, "without https://"),
    ("gmail", {**SIGNED, "signature_logo": ""}, "https address ending in .png"),
    ("outlook_mail", {**SIGNED, "signature_logo": "http://acme.example/logo.png"}, "https address ending in .png"),
    ("gmail", {**SIGNED, "signature_logo": "https://acme.example/logo.svg"}, "https address ending in .png"),
    ("mailgun", {**SIGNED, "signature_logo": 'https://acme.example/a"b.png'}, "https address ending in .png"),
    ("gmail", {**SIGNED, "signature_logo": "https://acme.example/logo.png\n"}, "https address ending in .png"),
    ("gmail", {**SIGNED, "signature_logo": "https://acme.example/logo.png?v=2"}, "https address ending in .png"),
    ("gmail", {**SIGNED, "signature_logo": "https://../logo.png"}, "https address ending in .png"),
])  # fmt: skip
def test_bad_settings_are_refused(conn: sqlite3.Connection, name: str, settings: dict[str, str], reason: str) -> None:
    with pytest.raises(ig.IntegrationError, match=reason):
        ig.connect(conn, "acme", name, REFS[name], settings=settings)


@pytest.mark.parametrize("name", list(BASE))
def test_each_provider_passes_a_read_only_test(conn: sqlite3.Connection, name: str) -> None:
    fake = Fake()
    on(conn, name, fake)
    assert not fake.writes()  # the test sends no email and makes no draft


@pytest.mark.parametrize("name, route, reason", [
    ("gmail", ("/gmail/v1/users/me/profile", (200, {"emailAddress": "other@acme.example"})), "not the from address"),
    ("outlook_mail", ("/v1.0/me", (200, [])), "not the from address"),
    ("sendgrid", ("/v3/scopes", (200, {"scopes": ["stats.read"]})), "Mail Send permission"),
    ("mailgun", ("/v3/domains/mg.acme.example", (200, {"domain": {"state": "unverified"}})), "not verified"),
    ("mailgun", ("/v3/domains/mg.acme.example", (200, [])), "not verified"),
])  # fmt: skip
def test_a_test_fails_when_the_account_cannot_send_as_from(conn: sqlite3.Connection, name: str,
                                                          route: tuple[str, Any], reason: str) -> None:  # fmt: skip
    ig.connect(conn, "acme", name, REFS[name], settings=BASE[name])
    ok, detail = ig.test(conn, "acme", name, transport=Fake(dict([route])), audit=guard.ListAudit(),
                         monitor=Monitor(), env=ENV, sleep=lambda s: None)  # fmt: skip
    assert not ok and reason in detail


def test_mailgun_from_must_be_on_the_domain_and_eu_uses_the_eu_api(conn: sqlite3.Connection) -> None:
    ig.connect(conn, "acme", "mailgun", KEY, settings={"from": "a@other.example", "domain": "mg.acme.example"})
    ok, detail = ig.test(conn, "acme", "mailgun", transport=Fake(), audit=guard.ListAudit(), monitor=Monitor(),
                         env=ENV)  # fmt: skip
    assert not ok and "sending domain" in detail
    c = ig.connect(conn, "acme", "mailgun", KEY, settings={**BASE["mailgun"], "region": "eu"})
    assert ig.base_url(c) == "https://api.eu.mailgun.net"


def test_one_email_provider_at_a_time(conn: sqlite3.Connection) -> None:
    on(conn, "gmail")
    ig.connect(conn, "acme", "sendgrid", KEY, settings=BASE["sendgrid"])
    ig.test(conn, "acme", "sendgrid", transport=Fake(), audit=guard.ListAudit(), monitor=Monitor(), env=ENV)
    with pytest.raises(ig.IntegrationError, match="turn off gmail first"):
        ig.enable(conn, "acme", "sendgrid")


# --- preview (the default) ----------------------------------------------------------------------------------------


def test_preview_is_the_default_and_sends_nothing(conn: sqlite3.Connection) -> None:
    on(conn, "gmail")
    fake = Fake()
    m = mailer(conn, fake)
    assert m.mode == "preview"
    assert m.send(MSG).status == "previewed" and not fake.sent
    (row,) = mail.sends(conn, "acme")
    assert (row["mode"], row["status"]) == ("preview", "previewed")
    stored = json.dumps([dict(r) for r in conn.execute("SELECT * FROM email_sends")])
    assert "example.com" not in stored.lower() and mail.email_hash(" prospect@example.com") in stored


# --- checks before every message -------------------------------------------------------------------------------


@pytest.mark.parametrize("message, reason", [
    (mail.Message("bad id!", "a@b.example", "s", "b"), "bad message id"),
    (mail.Message("m1", "a@b.example\r\nBcc: c@d.example", "s", "b"), "bad recipient"),
    (mail.Message("m1", "a@b.example", "Hi\r\nBcc: c@d.example", "b"), "subject"),
    (mail.Message("m1", "a@b.example", "s", " "), "body"),
])  # fmt: skip
def test_malformed_messages_are_skipped(conn: sqlite3.Connection, message: mail.Message, reason: str) -> None:
    on(conn, "gmail")
    out = mailer(conn, Fake()).send(message)
    assert out.status == "skipped" and reason in out.detail


def test_suppressed_recipients_are_never_sent(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", mode="live", **{k: v for k, v in LIVE.items() if k != "mode"})
    mail.suppress(conn, "acme", "prospect@example.com")
    mail.suppress(conn, "acme", "PROSPECT@example.com", "hard_bounce")  # idempotent
    fake = Fake()
    assert mailer(conn, fake).send(MSG).detail == "the recipient is on the do-not-email list" and not fake.sent
    with pytest.raises(mail.MailError):
        mail.suppress(conn, "acme", "nope")


# --- draft and live -------------------------------------------------------------------------------------------


def test_gmail_draft_lands_in_drafts_with_the_message(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **DRAFT)
    fake = Fake()
    out = mailer(conn, fake).send(MSG)
    assert (out.status, out.detail) == ("drafted", "d-1")
    (req,) = fake.writes()
    assert req.url.endswith("/drafts")
    raw = json.loads(req.body or b"{}")["message"]["raw"]
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(raw))
    assert parsed["To"] == MSG.to and parsed["From"] == "sdr@acme.example" and parsed["List-Unsubscribe"]
    assert "62701" in parsed.get_payload()  # a draft carries the footer: a person may send it as is


def test_live_gmail_send_carries_the_footer_and_unsubscribe_header(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE, from_name="Ana at Acme")
    fake = Fake()
    out = mailer(conn, fake).send(MSG)
    assert (out.status, out.detail) == ("sent", "g-1")
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(json.loads(fake.writes()[0].body or b"{}")["raw"]))
    assert parsed["From"] == "Ana at Acme <sdr@acme.example>"
    assert parsed["List-Unsubscribe"] == "<mailto:optout@acme.example?subject=unsubscribe>"
    text = parsed.get_payload()
    assert "1 Main St, Springfield, IL 62701" in text and "optout@acme.example" in text


def test_each_message_id_is_sent_at_most_once(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    fake = Fake()
    m = mailer(conn, fake)
    assert m.send(MSG).status == "sent"
    assert m.send(MSG).detail == "this message id was already handled" and len(fake.writes()) == 1
    assert m.send(mail.Message("m2", "b@example.com", "s", "b")).status == "sent" and len(fake.writes()) == 2
    assert sum(r.url.endswith("/token") for r in fake.sent) == 1  # one sign-in per run, reused


UNSET = {k: v for k, v in ENV.items() if k != "GTM_SENDING_MODE"}


@pytest.mark.parametrize(("env", "why"), [
    (UNSET, "GTM_SENDING_MODE is not live (unset or mock: the kill switch)"),
    ({**ENV, "GTM_SENDING_MODE": "mock"}, "GTM_SENDING_MODE is not live (unset or mock: the kill switch)"),
    ({**ENV, "GTM_SENDING_MODE": "off"}, "GTM_SENDING_MODE must be mock or live, not 'off'"),
    ({**ENV, "GTM_SENDING_MODE": "Live"}, "GTM_SENDING_MODE must be mock or live, not 'Live'"),
    ({**ENV, "GTM_SENDING_MODE": ""}, "GTM_SENDING_MODE must be mock or live, not ''"),
])  # fmt: skip
def test_nothing_leaves_unless_sending_mode_is_live(
        conn: sqlite3.Connection, env: dict[str, str], why: str) -> None:  # fmt: skip
    on(conn, "gmail", **LIVE)
    fake = Fake()
    m = mailer(conn, fake)
    m.env = env
    out = m.send(MSG)
    assert m.mode == "preview" and out.status == "previewed" and why in out.detail and not fake.writes()
    m.env = ENV
    assert m.mode == "live" and m.held() is None and m.send(MSG).status == "sent"  # the preview didn't spend the id


def test_a_preview_does_not_spend_the_id(conn: sqlite3.Connection) -> None:
    on(conn, "gmail")
    assert mailer(conn, Fake()).send(MSG).status == "previewed"
    on(conn, "gmail", **LIVE)
    assert mailer(conn, Fake()).send(MSG).status == "sent"


def test_without_a_persons_yes_nothing_is_sent(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    fake = Fake()
    out = mailer(conn, fake, yes=False).send(MSG)
    assert out.status == "refused" and not fake.writes()
    assert mail.sends(conn, "acme")[0]["status"] == "refused"


@pytest.mark.parametrize("name, extra", [("outlook_mail", {}), ("sendgrid", {}), ("mailgun", {})])
def test_live_sends_for_the_other_providers(conn: sqlite3.Connection, name: str, extra: dict[str, str]) -> None:
    on(conn, name, **LIVE, from_name="Ana", **extra)
    fake = Fake()
    out = mailer(conn, fake).send(MSG)
    assert out.status == "sent"
    (req,) = fake.writes()
    if name == "outlook_mail":
        body = json.loads(req.body or b"{}")
        assert body["saveToSentItems"] is True and "optout@acme.example" in body["message"]["body"]["content"]
    elif name == "sendgrid":
        body = json.loads(req.body or b"{}")
        assert out.detail == "sg-1" and body["headers"]["List-Unsubscribe"].startswith("<mailto:optout@acme.example")
        assert body["tracking_settings"]["open_tracking"]["enable"] is False and body["from"]["name"] == "Ana"
    else:
        form = parse_qs((req.body or b"").decode())
        assert form["o:tracking"] == ["no"] and form["to"] == [MSG.to] and form["h:List-Unsubscribe"] and out.detail == "<m-1@mg.acme.example>"
        assert req.headers["Authorization"].startswith("Basic ")


def test_outlook_draft_and_failed_sends_are_recorded(conn: sqlite3.Connection) -> None:
    on(conn, "outlook_mail", **DRAFT)
    assert mailer(conn, Fake()).send(MSG).detail == "o-1"
    ig.disable(conn, "acme", "outlook_mail")
    on(conn, "sendgrid", **LIVE)
    out = mailer(conn, Fake({"/v3/mail/send": (400, {})})).send(mail.Message("m2", MSG.to, "s", "b"))
    assert (out.status, out.detail) == ("failed", "HTTP 400")
    assert mail.sends(conn, "acme")[-1]["status"] == "failed"


def test_odd_replies_still_count_as_sent(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    assert mailer(conn, Fake({"/gmail/v1/users/me/messages/send": (200, [])})).send(MSG).detail == ""
    on(conn, "gmail", **DRAFT)
    out = mailer(conn, Fake({"/gmail/v1/users/me/drafts": (200, [])})).send(mail.Message("m3", MSG.to, "s", "b"))
    assert out.status == "drafted"
    ig.disable(conn, "acme", "gmail")
    on(conn, "outlook_mail", **DRAFT)
    out = mailer(conn, Fake({"/v1.0/me/messages": (201, [])})).send(mail.Message("m4", MSG.to, "s", "b"))
    assert out.status == "drafted"
    ig.disable(conn, "acme", "outlook_mail")
    on(conn, "mailgun", **LIVE, domain_daily_limit="10")  # a fourth message to example.com today
    out = mailer(conn, Fake({"/v3/mg.acme.example/messages": (200, [])})).send(mail.Message("m5", MSG.to, "s", "b"))
    assert out.status == "sent"


def test_the_daily_limit_stops_sending(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE, daily_limit="1")
    m = mailer(conn, Fake())
    assert m.send(MSG).status == "sent"
    assert m.send(mail.Message("m2", "b@example.com", "s", "b")).detail == "today's sending limit is spent"


def test_no_provider_on_is_an_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(ig.IntegrationError, match="no email provider is on"):
        mailer(conn, Fake())


def test_preview_text_shows_what_the_recipient_sees() -> None:
    text = json.loads(mail.preview_text(MSG, {**BASE["gmail"], **LIVE}))
    assert text["subject"] == MSG.subject and "62701" in text["body"] and "List-Unsubscribe" in text["headers"]


# --- the signature ----------------------------------------------------------------------------------------------


def both(name: str, req: Request) -> tuple[str, str | None]:
    """The plain words and the HTML that this provider was given."""
    if name == "mailgun":
        form = parse_qs((req.body or b"").decode())
        return form["text"][0], form["html"][0] if "html" in form else None
    body = json.loads(req.body or b"{}")
    if name == "sendgrid":
        kinds = [c["type"] for c in body["content"]]
        assert kinds == ["text/plain", "text/html"][: len(kinds)]  # SendGrid refuses any other order
        return body["content"][0]["value"], body["content"][1]["value"] if len(kinds) > 1 else None
    if name == "outlook_mail":
        content = body["message"]["body"]
        assert content["contentType"] in ("Text", "HTML")
        return content["content"], content["content"] if content["contentType"] == "HTML" else None
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(body["raw"]))
    parts = parsed.get_payload() if parsed.is_multipart() else [parsed]
    assert isinstance(parts, list) and (len(parts) == 1 or parsed.get_content_type() == "multipart/alternative")
    words = [bytes(p.get_payload(decode=True)).decode() for p in parts]  # type: ignore[union-attr]
    return words[0], words[1] if len(words) > 1 else None


@pytest.mark.parametrize("name", list(BASE))
def test_every_provider_sends_the_signature_with_its_logo(conn: sqlite3.Connection, name: str) -> None:
    on(conn, name, **LIVE, **SIGNATURE)
    fake = Fake()
    body = "Hi <b>Ana</b>,\nSee https://acme.example/a?b=1&c=2.\nBest,\nAna\n"
    assert mailer(conn, fake).send(mail.Message("m1", MSG.to, "Hello", body)).status == "sent"
    text, page = both(name, fake.writes()[0])
    assert page is not None
    assert '<img src="https://acme.example/logo.png" width="72" height="72"' in page
    assert "Ana &amp; Co</div>" in page and "Founder, &lt;Acme&gt;</div>" in page and "<Acme>" not in page
    assert '<a href="mailto:sdr@acme.example"' in page and '<a href="https://acme.example" ' in page
    assert "Hi &lt;b&gt;Ana&lt;/b&gt;,<br>" in page  # words in a body can't act as markup
    assert '<a href="https://acme.example/a?b=1&amp;c=2">https://acme.example/a?b=1&amp;c=2</a>.<br>' in page
    assert "1 Main St, Springfield, IL 62701" in page
    assert 'unsubscribe at <a href="mailto:optout@acme.example">' in page
    if name != "outlook_mail":  # Microsoft writes the plain text copy itself
        assert "Ana\n\nAna & Co\nFounder, <Acme>\nsdr@acme.example | acme.example\n\n--\n1 Main St" in text


@pytest.mark.parametrize("name", list(BASE))
def test_without_a_signature_email_stays_plain_text(conn: sqlite3.Connection, name: str) -> None:
    on(conn, name, **LIVE, from_name="Ana")
    fake = Fake()
    assert mailer(conn, fake).send(MSG).status == "sent"
    text, page = both(name, fake.writes()[0])
    assert page is None and text.strip() == (f"{MSG.body}\n\n--\n{FOOT['postal_address']}\n"
                                             f"To stop these emails, unsubscribe at {FOOT['unsubscribe']}.")  # fmt: skip


@pytest.mark.parametrize(("key", "there", "not_there"), [
    ("signature_role", "Founder, &lt;Acme&gt;", ("<img", "https://acme.example")),
    ("signature_website", 'href="https://acme.example"', ("<img", "Founder")),
    ("signature_logo", "<img", ("Founder", 'href="https://acme.example"')),
])  # fmt: skip
def test_one_signature_setting_is_enough(key: str, there: str, not_there: tuple[str, ...]) -> None:
    settings = {"from": "sdr@acme.example", **LIVE, "from_name": "Ana", key: SIGNATURE[key]}
    raw = email.message_from_bytes(mail.rfc822(MSG, settings)).get_payload()
    page = bytes(raw[1].get_payload(decode=True)).decode()  # type: ignore[index, union-attr]
    assert there in page and "Ana</div>" in page and not any(word in page for word in not_there)


@pytest.mark.parametrize(("setting", "value", "href"), [
    ("unsubscribe", "o'brien@acme.example", "mailto:o%27brien@acme.example"),
    ("unsubscribe", "stop&go?x@acme.example", "mailto:stop%26go%3Fx@acme.example"),
    ("unsubscribe", "https-stop@acme.example", "mailto:https-stop@acme.example"),
    ("unsubscribe_url", "https://acme.example/u?t=ab~", "https://acme.example/u?t=ab~"),
    ("unsubscribe_url", "https://acme.example/u?a=1&b=2", "https://acme.example/u?a=1&amp;b=2"),
])  # fmt: skip
def test_the_opt_out_link_goes_exactly_where_the_setting_says(setting: str, value: str, href: str) -> None:
    page = mail._html(MSG, {**SIGNED, **LIVE, setting: value})
    assert page is not None and page.endswith(f'unsubscribe at <a href="{href}">{html.escape(value)}</a>.</div>')


@pytest.mark.parametrize(("body", "href"), [
    ("(see https://acme.example/x_(y)).", "https://acme.example/x_(y)"),
    ("Read https://acme.example/café, then", "https://acme.example/café"),
    ("“https://acme.example/a”", "https://acme.example/a"),
    ("https://acme.example/a’s page", "https://acme.example/a"),
    ("Old http://acme.example/a", "http://acme.example/a"),
    ("https://acme.example/a–it", "https://acme.example/a"),
    ("Is it https://acme.example/a?", "https://acme.example/a"),
    ("Write to httpteam@acme.example.", "mailto:httpteam@acme.example"),
    ("Write to 'o'neil@acme.example'", "mailto:o%27neil@acme.example"),
])  # fmt: skip
def test_an_address_in_a_body_is_linked_whole(body: str, href: str) -> None:
    assert f'<a href="{href}">' in mail._as_html(body)


def test_a_signature_in_preview_mode_has_no_footer_yet() -> None:
    page = mail._html(MSG, SIGNED)
    assert page is not None and "Ana &amp; Co</div>" in page and "unsubscribe" not in page


def test_an_uppercase_picture_name_is_fine(conn: sqlite3.Connection) -> None:
    ig.connect(conn, "acme", "gmail", OAUTH, settings={**SIGNED, "signature_logo": "https://acme.example/LOGO.PNG"})


def test_a_draft_carries_the_signature_and_the_approver_reads_it_first(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **DRAFT, **SIGNATURE)
    fake = Fake()
    assert mailer(conn, fake).send(MSG).status == "drafted"
    assert json.loads(fake.writes()[0].body or b"{}")["message"]["raw"]
    shown = json.loads(mail.preview_text(MSG, {**SIGNED, **DRAFT}))
    assert "Ana & Co\nFounder, <Acme>\nsdr@acme.example | acme.example" in shown["body"]
    assert shown["logo"] == "https://acme.example/logo.png"
    assert json.loads(mail.preview_text(MSG, {**BASE["gmail"], **DRAFT}))["logo"] == ""


def test_the_longest_body_is_laid_out_at_once() -> None:
    started = datetime.now(UTC)
    for body in ("a" * mail.MAX_BODY, "https://" * 2_500, "a@" * 10_000, "a.a-" * 5_000, "https://(" * 2_200):
        assert mail.rfc822(mail.Message("m", MSG.to, "s", body), {**SIGNED, **LIVE})
    assert datetime.now(UTC) - started < timedelta(seconds=5)


# --- command line ---------------------------------------------------------------------------------------------


def test_command_line_suppress_and_sends(tmp_path: Any, conn: sqlite3.Connection) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()
    assert cli.run(["--db", db, "--tenant", "acme", "suppress", "a@example.com"], say=out.append) == 0
    c = warehouse.connect(db)
    on(c, "gmail")
    mailer(c, Fake()).send(MSG)
    c.close()
    assert cli.run(["--db", db, "--tenant", "acme", "sends"], say=out.append) == 0
    assert out[0] == "added to the do-not-email list" and "acc-1.con-1.0" in out[1] and "previewed" in out[1]


def test_sends_lists_the_last_ones_unless_asked_for_all(tmp_path: Any) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()
    conn = warehouse.connect(db)
    warehouse.migrate(conn)
    with conn:
        conn.executemany("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                         "('acme', ?, 'gmail', '2026-07-01T00:00:00Z', 'live', 'x', 'sent')",
                         [(f"m{n:02}",) for n in range(53)])  # fmt: skip
    conn.close()
    assert cli.run(["--db", db, "--tenant", "acme", "sends"], say=out.append) == 0
    assert len(out) == 51 and out[0] == "  3 earlier not shown: add --all" and " m03 " in out[1] and " m52 " in out[-1]
    out.clear()
    assert cli.run(["--db", db, "--tenant", "acme", "sends", "--all"], say=out.append) == 0
    assert len(out) == 53 and " m00 " in out[0]


# --- id lifecycle, one-click unsubscribe, approval preview ---------------------------------------------------


def test_a_clear_failure_or_a_no_frees_the_id_and_an_unclear_one_spends_it(conn: sqlite3.Connection) -> None:
    on(conn, "sendgrid", **LIVE)
    assert mailer(conn, Fake({"/v3/mail/send": (401, {})})).send(MSG).status == "failed"
    assert mailer(conn, Fake(), yes=False).send(MSG).status == "refused"
    assert mailer(conn, Fake({"/v3/mail/send": (500, {})})).send(MSG).status == "unknown"
    out = mailer(conn, Fake()).send(MSG)
    assert out.detail == "this message id was already handled"  # it may have gone out: never risk a second copy
    assert "may have been sent" in mail.sends(conn, "acme")[0]["detail"]


def test_a_failed_sign_in_frees_the_id(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    assert mailer(conn, Fake({"/token": (400, {})})).send(MSG).status == "failed"
    assert mailer(conn, Fake()).send(MSG).status == "sent"


def test_an_id_another_worker_holds_is_skipped(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    with conn:
        conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, status) VALUES "
                     "('acme', ?, 'gmail', ?, 'live', 'h', 'sending')", (MSG.message_id, ig._now()))  # fmt: skip
    fake = Fake()
    assert mailer(conn, fake).send(MSG).detail == "this message id was already handled" and not fake.writes()
    on(conn, "gmail")
    assert mailer(conn, fake).send(MSG).detail == "this message id was already handled"


def test_one_click_unsubscribe_when_the_business_has_a_web_address(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE, unsubscribe_url="https://acme.example/unsubscribe?list=sales")
    fake = Fake()
    mailer(conn, fake).send(MSG)
    parsed = email.message_from_bytes(base64.urlsafe_b64decode(json.loads(fake.writes()[0].body or b"{}")["raw"]))
    assert " ".join(parsed["List-Unsubscribe"].split()).startswith("<https://acme.example/unsubscribe?list=sales>, <mailto:")
    assert parsed["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "unsubscribe at https://acme.example/unsubscribe?list=sales" in bytes(parsed.get_payload(decode=True)).decode()
    with pytest.raises(ig.IntegrationError, match="unsubscribe_url"):
        ig.connect(conn, "acme", "gmail", OAUTH, settings={**BASE["gmail"], "unsubscribe_url": "http://x y"})


def test_the_approver_sees_the_message_before_saying_yes(conn: sqlite3.Connection,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.setenv("GTM_SENDING_MODE", "live")  # with no env given, the process environment is read
    on(conn, "outlook_mail", **LIVE, from_name="Ana")
    fake, seen = Fake(), list[str]()

    def client(c: ig.Connection, **kw: Any) -> Client:
        return ig.client(c, transport=fake, audit=guard.ListAudit(), monitor=Monitor(), env=ENV, **kw)

    def approve(action: guard.Action) -> bool:
        seen.append(m.pending)
        return True

    m = mail.Mailer(conn, "acme", client, approve=approve)
    assert m.send(MSG).status == "sent" and m.pending == ""
    assert "62701" in seen[0] and MSG.subject in seen[0]
    body = json.loads(fake.writes()[0].body or b"{}")
    assert body["message"]["from"] == {"emailAddress": {"address": "sdr@acme.example", "name": "Ana"}}


def test_mailgun_accepts_from_on_the_domain_itself(conn: sqlite3.Connection) -> None:
    ig.connect(conn, "acme", "mailgun", KEY, settings={"from": "a@acme.example", "domain": "acme.example"})
    routes = {"/v3/domains/acme.example": (200, {"domain": {"state": "active"}})}
    assert ig.test(conn, "acme", "mailgun", transport=Fake(routes), audit=guard.ListAudit(), monitor=Monitor(),
                   env=ENV)[0]  # fmt: skip


def test_command_line_email_test_drafts_or_sends_one_message_to_the_sender(tmp_path: Any) -> None:
    db, out = str(tmp_path / "w.db"), list[str]()
    c = warehouse.connect(db)
    warehouse.migrate(c)
    on(c, "gmail", **DRAFT)
    c.close()
    fake = Fake()

    def run(answer: str, env: dict[str, str] = ENV) -> int:
        return cli.run(["--db", db, "--tenant", "acme", "email-test"], transport=fake, env=env, say=out.append,
                       ask=lambda prompt: answer)  # fmt: skip

    assert run("n") == 1 and not fake.writes() and out[-1] == "not sent: not approved by a person"
    assert run("y") == 0 and out[-1] == "drafted: d-1. Check the Drafts folder of sdr@acme.example."
    raw = json.loads(fake.writes()[0].body or b"{}")["message"]["raw"]
    assert email.message_from_bytes(base64.urlsafe_b64decode(raw))["To"] == "sdr@acme.example"
    c = warehouse.connect(db)
    on(c, "gmail", **LIVE)
    c.close()
    assert run("y", {**ENV, "GTM_SENDING_MODE": "mock"}) == 1
    assert out[-1] == ("refused: email-test makes a draft or sends one message, and GTM_SENDING_MODE is not live "
                       "(unset or mock: the kill switch)")
    assert run("y") == 0 and out[-1] == "sent: g-1. Check the inbox of sdr@acme.example."
    raw = json.loads(fake.writes()[-1].body or b"{}")["raw"]
    assert fake.writes()[-1].url.endswith("/messages/send")
    assert email.message_from_bytes(base64.urlsafe_b64decode(raw))["To"] == "sdr@acme.example"
    c = warehouse.connect(db)
    on(c, "gmail", mode="preview")
    c.close()
    assert run("y") == 1 and out[-1] == "refused: email-test makes a draft or sends one message, and gmail is in preview mode"


@pytest.mark.parametrize("limit", ["daily_limit", "domain_daily_limit", "same_id"])
def test_overlap_at_approval(tmp_path: Any, limit: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    path = tmp_path / "mail.db"
    db = warehouse.connect(path)
    warehouse.migrate(db)
    on(db, "gmail", **LIVE, **({} if limit == "same_id" else {limit: "1"}))
    db.close()
    gate = Barrier(2, timeout=10)

    def send(i: int) -> tuple[str, int]:
        conn = warehouse.connect(path)
        try:
            fake = Fake()
            sender = mailer(conn, fake)
            sender.approve = lambda action: gate.wait() >= 0
            msg = MSG if limit == "same_id" else mail.Message(str(i), f"rep{i}@acme.example", "Hi", "Test")
            return sender.send(msg).status, len(fake.writes())
        finally:
            conn.close()

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, [1, 2])) == [("sent", 1), ("skipped", 0)]


def test_mode_change_and_lock_timeout_prevent_dispatch(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    fake = Fake()
    sender = mailer(conn, fake)
    sender.env = dict(ENV)
    def disable(action: guard.Action) -> bool:
        sender.env = {}
        return True

    sender.approve = disable
    assert sender.send(MSG).status == "skipped"
    conn.execute("BEGIN IMMEDIATE")
    assert mailer(conn, fake).send(MSG).status == "skipped"
    assert not fake.writes()


@pytest.mark.parametrize("message, reason", [
    (mail.Message("m", "=?utf-8?q?bob?=@acme.example", "s", "b"), "bad recipient address"),
    (mail.Message("m", "p@example.com", "Alder\u2028Labs", "b"), "can't be built"),
])  # fmt: skip
def test_a_message_that_would_change_or_break_in_its_headers_is_skipped(conn: sqlite3.Connection,
                                                                       message: mail.Message, reason: str) -> None:  # fmt: skip
    on(conn, "gmail", **LIVE)
    fake = Fake()
    out = mailer(conn, fake).send(message)
    assert out.status == "skipped" and reason in out.detail and fake.writes() == []


def test_a_reply_that_is_not_json_may_have_been_sent_and_a_failed_sign_in_says_so(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    out = mailer(conn, Fake({"/gmail/v1/users/me/messages/send": (200, b"<html>")})).send(MSG)
    assert (out.status, out.detail) == ("unknown", "JSONDecodeError")
    out = mailer(conn, Fake({"/token": (400, {})})).send(mail.Message("m2", "p@example.com", "s", "b"))
    assert out.status == "failed" and "sign" in out.detail


def test_emailed_since_counts_one_business_and_not_its_own_tests(conn: sqlite3.Connection) -> None:
    on(conn, "gmail", **LIVE)
    m, since = mailer(conn, Fake()), datetime.now(UTC) - timedelta(days=30)
    m.send(mail.Message("email-test.1", "p@example.com", "s", "b"))
    assert not mail.emailed_since(conn, "acme", "p@example.com", since)
    m.send(mail.Message("m1", "p@example.com", "s", "b"))
    assert mail.emailed_since(conn, "acme", "P@example.com", since)
    assert not mail.emailed_since(conn, "globex", "p@example.com", since)
