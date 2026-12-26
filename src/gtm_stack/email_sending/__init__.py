"""Bring-your-own email sending: outbound email goes through the business's own Gmail, Outlook, SendGrid or Mailgun.

Nothing reaches a prospect by default. Each provider has a `mode`:

    preview  (default) the message is checked and logged, and nothing leaves GTM Stack
    draft    Gmail and Outlook only: the message lands in the sender's Drafts, and a person sends it from there
    live     the message is sent, and each send still waits for a person's yes

Every message, in every mode, must pass the same checks first: valid addresses, no line breaks in headers, the
recipient and its domain not on the business's do-not-email lists, sending not paused for the bounce or complaint
rate, the sender's daily limit (default 50) and the per-company limit (default 3 to one company in 24 hours) not
spent, a live SendGrid or Mailgun sender's bounce lists read in the last 24 hours, and a message id never used
before (so a retry can never send twice). Bounces, complaints and opt-outs come back through `health` and put the
address on the do-not-email list. Live mode also needs the business's postal
address and an unsubscribe address, which go into every message's footer and its List-Unsubscribe header.

The switch over all of it: drafts and sends leave only while `GTM_SENDING_MODE=live`. Unset or `mock` (the incident
runbook's kill switch), every provider acts as if it were in preview mode, whatever its own mode says.

Recipient addresses are used only in memory, for the one call that sends: GTM Stack records a hash of each.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import html
import json
import os
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any
from urllib.parse import quote

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client
from gtm_stack.email_sending import suppression as sup
from gtm_stack.quality.dedupe import base_domain

MODES = ("preview", "draft", "live")
DAILY_LIMIT = 50  # messages per sender per day unless the business sets `daily_limit`: protects its domain's reputation
DOMAIN_DAILY_LIMIT = 3  # messages per company per 24 hours (`domain_daily_limit`): no flood into one company
LISTS_FRESH = timedelta(hours=24)  # a live sender with bounce lists must have read them this recently
ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})+")
MAX_SUBJECT, MAX_BODY = 200, 20_000
SIGNATURE = ("signature_role", "signature_website", "signature_logo")  # any of them turns the signature on
GOOGLE_SIGNIN = "https://oauth2.googleapis.com/token"
MICROSOFT_SIGNIN = "https://login.microsoftonline.com/{directory_id}/oauth2/v2.0/token"


class MailError(ig.IntegrationError):
    """A message was not sent: the reason names the check, never the address."""


def email_hash(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode()).hexdigest()


def domain_hash(address_or_domain: str) -> str:
    """The hash of an address's domain (or of a bare domain), as domain blocks store it."""
    return hashlib.sha256(address_or_domain.strip().lower().rsplit("@", 1)[-1].encode()).hexdigest()


def _parents(address: str) -> list[str]:
    """The hashes of the address's domain and each parent with two or more labels: a block on acme.example covers
    eu.acme.example too."""
    labels = address.strip().lower().rsplit("@", 1)[-1].split(".")
    return [domain_hash(".".join(labels[i:])) for i in range(len(labels) - 1)]


def company_hash(address: str) -> str | None:
    """The hash of the recipient's company (its registrable domain), or None for a shared webmail address, which
    belongs to no company and so has no per-company limit."""
    base = base_domain(address.strip().lower().rsplit("@", 1)[-1])
    return None if base is None else hashlib.sha256(base.encode()).hexdigest()


@dataclass(frozen=True)
class Message:
    """One email. `message_id` is the business's own id for it (such as lead + sequence step): each id is sent at
    most once, ever."""

    message_id: str
    to: str
    subject: str
    body: str
    campaign: str = ""  # a do-not-email entry scoped to this campaign or list stops the message too
    list_id: str = ""


# --- settings -------------------------------------------------------------------------------------------------


def _check(drafts: bool) -> Callable[[Mapping[str, str]], None]:
    def check(s: Mapping[str, str]) -> None:
        if not ADDRESS.fullmatch(s.get("from", "")):
            raise ig.IntegrationError("from must be the sending address, such as sdr@acme.example")
        mode = s.get("mode", "preview")
        if mode not in MODES or (mode == "draft" and not drafts):
            allowed = MODES if drafts else ("preview", "live")
            raise ig.IntegrationError(f"mode must be one of {', '.join(allowed)}")
        if mode != "preview":  # a draft is one click from a prospect, so it carries the same footer as a send
            if not ADDRESS.fullmatch(s.get("unsubscribe", "")):
                raise ig.IntegrationError(f"{mode} mode needs unsubscribe, an address that takes opt-out requests")
            if not 10 <= len(s.get("postal_address", "").strip()) <= 200:
                raise ig.IntegrationError(f"{mode} mode needs postal_address, the business's mailing address")
        url = s.get("unsubscribe_url", "")
        if url and not re.fullmatch(r"https://[A-Za-z0-9.-]+(/[A-Za-z0-9._~/?=&%-]*)?", url):
            raise ig.IntegrationError("unsubscribe_url must be an https address with no spaces")
        for key in ("daily_limit", "domain_daily_limit"):
            if key in s and not (s[key].isascii() and s[key].isdigit() and 1 <= int(s[key]) <= 10_000):
                raise ig.IntegrationError(f"{key} must be a whole number from 1 to 10000")
        for key in ("from_name", "postal_address"):
            if any(ch in s.get(key, "") for ch in "\r\n"):
                raise ig.IntegrationError(f"{key} must be one line")
        _check_signature(s)

    return check


def _check_signature(s: Mapping[str, str]) -> None:
    on = [key for key in SIGNATURE if key in s]
    if on and (not s.get("from_name", "").strip() or not s["from_name"].isprintable()):
        raise ig.IntegrationError(f"{on[0]} needs from_name, the name the signature starts with, on one line")
    role = s.get("signature_role", "Founder")
    if not role.strip() or len(role) > 100 or not role.isprintable():
        raise ig.IntegrationError("signature_role must be one line of 1 to 100 characters, such as Founder, Acme")
    if not re.fullmatch(r"([A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,63}(/[A-Za-z0-9._~/-]*)?",
                        s.get("signature_website", "a.example")):  # fmt: skip
        raise ig.IntegrationError("signature_website must be a web address without https://, such as acme.example")
    if not re.fullmatch(r"https://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+/[A-Za-z0-9._~/-]+\.(?i:png|jpg|jpeg|gif)",
                        s.get("signature_logo", "https://a.example/logo.png")):  # fmt: skip
        raise ig.IntegrationError("signature_logo must be an https address ending in .png, .jpg or .gif, with only "
                                  "letters, digits and . _ ~ / - in it")  # fmt: skip


def _mailgun_check(s: Mapping[str, str]) -> None:
    _check(False)(s)
    if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", s.get("domain", "")):
        raise ig.IntegrationError("domain must be your Mailgun sending domain, such as mg.acme.example")
    if s.get("region", "us") not in ("us", "eu"):
        raise ig.IntegrationError("region must be us or eu")


def mode(c: ig.Connection) -> str:
    return c.settings.get("mode", "preview")


# --- the message --------------------------------------------------------------------------------------------


def _sends(s: Mapping[str, str]) -> bool:
    return s.get("mode", "preview") != "preview"


def _footer(s: Mapping[str, str]) -> str:
    """Every draft and send ends with the business's postal address and a way to opt out (CAN-SPAM)."""
    if not _sends(s):
        return ""
    where = s.get("unsubscribe_url") or s["unsubscribe"]
    return f"\n\n--\n{s['postal_address'].strip()}\nTo stop these emails, unsubscribe at {where}."


def _signature(s: Mapping[str, str]) -> list[str]:
    """The signature's lines of text, or none when the business hasn't set one up."""
    if not any(key in s for key in SIGNATURE):
        return []
    links = " | ".join([s["from"], *([s["signature_website"]] if "signature_website" in s else [])])
    return [s["from_name"].strip(), *([s["signature_role"].strip()] if "signature_role" in s else []), links]


def _text(m: Message, s: Mapping[str, str]) -> str:
    """The words of the message: the body, the signature and the footer."""
    signature = _signature(s)
    return (f"{m.body.rstrip()}\n\n" + "\n".join(signature) if signature else m.body) + _footer(s)


# Web and email addresses in a body, without the punctuation that follows them. Length limits keep long bodies fast.
LINK = re.compile(r"(https?://(?:[^\s<>\"()“”‘’…—–]|\([^\s<>\"()“”‘’…—–]{0,200}\)){1,2000}(?<![.,;:!?'\]])|"
                  r"[A-Za-z0-9][A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{0,63}"
                  r"@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})+)")  # fmt: skip


def _link(to: str, style: str = "") -> str:
    """A web or email address as a link to exactly that address."""
    where = to if to.startswith(("http://", "https://")) else "mailto:" + quote(to, safe="@")
    return f'<a href="{html.escape(where)}"{style}>{html.escape(to)}</a>'


def _as_html(text: str) -> str:
    """Plain text as HTML: nothing in it can act as markup, and addresses can still be clicked."""
    return "".join(_link(part) if i % 2 else html.escape(part).replace("\n", "<br>\n")
                   for i, part in enumerate(LINK.split(text)))  # every second part is an address  # fmt: skip


def _html(m: Message, s: Mapping[str, str]) -> str | None:
    """The same words with the signature laid out beside the logo, or None: without a signature, email is plain text.
    Tables and inline styles, because Outlook and Gmail drop the rest."""
    signature = _signature(s)
    if not signature:
        return None
    font, blue = "font-family:Arial,Helvetica,sans-serif;", "color:#1d47c4;text-decoration:none"
    name, *role, _ = map(html.escape, signature)
    links = _link(s["from"], f' style="{blue}"')
    if site := s.get("signature_website"):
        links += f' &nbsp;|&nbsp; <a href="https://{site}" style="{blue}">{site}</a>'
    # alt is empty because the company's name is in the text beside the logo
    logo = (f'<td style="padding-right:14px;vertical-align:middle"><img src="{s["signature_logo"]}" width="72" '
            'height="72" alt="" style="display:block;border:0;width:72px;height:72px"></td>'
            if "signature_logo" in s else "")  # fmt: skip
    who = f'<div style="{font}font-size:16px;line-height:22px;font-weight:bold;color:#141f3a">{name}</div>'
    who += "".join(f'<div style="{font}font-size:14px;line-height:20px;color:#141f3a">{line}</div>' for line in role)
    who += f'<div style="{font}font-size:13px;line-height:20px;color:#8a93ab;padding-top:4px">{links}</div>'
    words = f"{font}font-size:14px;line-height:21px;color:#222222"
    small = f"{font}font-size:12px;line-height:18px;color:#5b6478"
    out = s.get("unsubscribe_url") or s.get("unsubscribe", "")  # linked from the setting, not guessed from text
    before, _, after = _footer(s).rpartition(out) if _sends(s) else ("", "", "")
    footer = html.escape(before).replace("\n", "<br>\n") + (_link(out) + after if before else "")
    return (f'<div style="{words}">{_as_html(m.body.rstrip())}</div>\n<br>\n'
            '<table cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse"><tr>'
            f'{logo}<td style="vertical-align:middle">{who}</td></tr></table>\n'
            f'<div style="{small}">{footer}</div>')  # fmt: skip


def _headers(s: Mapping[str, str]) -> dict[str, str]:
    """List-Unsubscribe (RFC 2369), plus one-click (RFC 8058) when the business has an unsubscribe web address."""
    if not _sends(s):
        return {}
    links = [f"<mailto:{s['unsubscribe']}?subject=unsubscribe>"]
    if s.get("unsubscribe_url"):
        links.insert(0, f"<{s['unsubscribe_url']}>")
        return {"List-Unsubscribe": ", ".join(links), "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    return {"List-Unsubscribe": links[0]}


def _sender(s: Mapping[str, str]) -> str:
    return formataddr((s.get("from_name", ""), s["from"]))


def rfc822(m: Message, s: Mapping[str, str]) -> bytes:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = _sender(s), m.to, m.subject
    for key, value in _headers(s).items():
        msg[key] = value
    msg.set_content(_text(m, s))
    if page := _html(m, s):
        msg.add_alternative(page, subtype="html")
    return msg.as_bytes()


def _gmail(c: Client, m: Message, s: Mapping[str, str], draft: bool) -> str:
    raw = base64.urlsafe_b64encode(rfc822(m, s)).decode()
    if draft:
        reply = c.call("create_draft", "POST", "/gmail/v1/users/me/drafts", body={"message": {"raw": raw}}).json()
    else:
        reply = c.call("send", "POST", "/gmail/v1/users/me/messages/send", body={"raw": raw}).json()
    return str(reply.get("id", "")) if isinstance(reply, Mapping) else ""


def _outlook(c: Client, m: Message, s: Mapping[str, str], draft: bool) -> str:
    # Graph only takes custom X- headers, so an Outlook message carries its opt-out in the footer alone.
    page = _html(m, s)  # Graph takes one body, and makes the plain text copy of an HTML one itself
    body = {"contentType": "HTML", "content": page} if page else {"contentType": "Text", "content": _text(m, s)}
    message: dict[str, Any] = {"subject": m.subject, "body": body,
                               "toRecipients": [{"emailAddress": {"address": m.to}}]}  # fmt: skip
    if s.get("from_name"):
        message["from"] = {"emailAddress": {"address": s["from"], "name": s["from_name"]}}
    if draft:
        reply = c.call("create_draft", "POST", "/v1.0/me/messages", body=message).json()
        return str(reply.get("id", "")) if isinstance(reply, Mapping) else ""
    c.call("send", "POST", "/v1.0/me/sendMail", body={"message": message, "saveToSentItems": True})
    return ""  # Graph's sendMail answers 202 with no body


def _sendgrid(c: Client, m: Message, s: Mapping[str, str], draft: bool) -> str:
    sender = {"email": s["from"], **({"name": s["from_name"]} if s.get("from_name") else {})}
    content = [{"type": "text/plain", "value": _text(m, s)}]
    if page := _html(m, s):
        content.append({"type": "text/html", "value": page})
    resp = c.call("send", "POST", "/v3/mail/send", body={
        "personalizations": [{"to": [{"email": m.to}]}], "from": sender, "subject": m.subject,
        "content": content, "headers": _headers(s),
        "tracking_settings": {"click_tracking": {"enable": False}, "open_tracking": {"enable": False}}})  # fmt: skip
    return resp.headers.get("X-Message-Id", "")


def _mailgun(c: Client, m: Message, s: Mapping[str, str], draft: bool) -> str:
    form = {"from": _sender(s), "to": m.to, "subject": m.subject, "text": _text(m, s), "o:tracking": "no",
            **{f"h:{k}": v for k, v in _headers(s).items()}}  # fmt: skip
    if page := _html(m, s):
        form["html"] = page
    reply = c.call("send", "POST", f"/v3/{s['domain']}/messages", form=form).json()
    return str(reply.get("id", "")) if isinstance(reply, Mapping) else ""


SEND: dict[str, Callable[[Client, Message, Mapping[str, str], bool], str]] = {
    "gmail": _gmail, "outlook_mail": _outlook, "sendgrid": _sendgrid, "mailgun": _mailgun}  # fmt: skip


# --- tests: one harmless read, and the sender must be the account's own -----------------------------------------


def _gmail_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    me = c.call("profile", "GET", "/gmail/v1/users/me/profile").json()
    if not isinstance(me, Mapping) or str(me.get("emailAddress", "")).lower() != settings["from"].lower():
        raise MailError("gmail: the signed-in mailbox is not the from address")
    return "gmail: signed in as the from address"


def _outlook_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    me = c.call("me", "GET", "/v1.0/me", params={"$select": "mail,userPrincipalName"}).json()
    names = {str(me.get(k, "")).lower() for k in ("mail", "userPrincipalName")} if isinstance(me, Mapping) else set()
    if settings["from"].lower() not in names:
        raise MailError("outlook_mail: the signed-in mailbox is not the from address")
    return "outlook_mail: signed in as the from address"


def _sendgrid_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    scopes = c.call("scopes", "GET", "/v3/scopes").json()
    if not isinstance(scopes, Mapping) or "mail.send" not in (scopes.get("scopes") or []):
        raise MailError("sendgrid: the key cannot send mail (it needs the Mail Send permission)")
    return "sendgrid: key accepted, it can send mail"


def _mailgun_test(c: Client, s: Mapping[str, str], settings: Mapping[str, str]) -> str:
    reply = c.call("domain", "GET", f"/v3/domains/{settings['domain']}").json()
    domain = reply.get("domain") if isinstance(reply, Mapping) else None
    if not isinstance(domain, Mapping) or domain.get("state") != "active":
        raise MailError("mailgun: the domain is not verified in Mailgun yet")
    host = settings["from"].lower().rsplit("@", 1)[1]
    labels = settings["domain"].split(".")
    if host not in {settings["domain"], ".".join(labels[1:]) if len(labels) > 2 else settings["domain"]}:
        raise MailError("mailgun: the from address is not on the sending domain")
    return "mailgun: key accepted, the domain is verified"


def _basic(s: Mapping[str, str]) -> Mapping[str, str]:
    return {"Authorization": "Basic " + base64.b64encode(f"api:{s['api_key']}".encode()).decode()}


def _mailgun_base(s: Mapping[str, str]) -> str:
    return "https://api.eu.mailgun.net" if s.get("region") == "eu" else "https://api.mailgun.net"


COMMON = ("from", "from_name", "mode", "unsubscribe", "unsubscribe_url", "postal_address", "daily_limit",
          "domain_daily_limit", *SIGNATURE)
for _p in (
    ig.Provider("gmail", "email", "Gmail (Google Workspace)", "https://gmail.googleapis.com", ig.OAUTH_NEEDS,
                reads={"profile": "/gmail/v1/users/me/profile"},
                writes={"send": "/gmail/v1/users/me/messages/send", "create_draft": "/gmail/v1/users/me/drafts"},
                test=_gmail_test, headers=lambda s: {"Authorization": f"Bearer {s['access_token']}"},
                settings=COMMON, oauth=ig.OAuth(GOOGLE_SIGNIN), check_settings=_check(True)),
    ig.Provider("outlook_mail", "email", "Outlook mail (Microsoft 365)", "https://graph.microsoft.com",
                ig.OAUTH_NEEDS, reads={"me": "/v1.0/me"},
                writes={"send": "/v1.0/me/sendMail", "create_draft": "/v1.0/me/messages"}, test=_outlook_test,
                headers=lambda s: {"Authorization": f"Bearer {s['access_token']}"},
                settings=(*COMMON, "directory_id"),
                oauth=ig.OAuth(MICROSOFT_SIGNIN, "https://graph.microsoft.com/Mail.Send "
                               "https://graph.microsoft.com/Mail.ReadWrite https://graph.microsoft.com/User.Read "
                               "offline_access"), check_settings=_check(True)),
    ig.Provider("sendgrid", "email", "SendGrid", "https://api.sendgrid.com", ("api_key",),
                reads={"scopes": "/v3/scopes", "bounces": "/v3/suppression/bounces",
                       "complaints": "/v3/suppression/spam_reports", "unsubscribes": "/v3/suppression/unsubscribes"},
                writes={"send": "/v3/mail/send"},
                test=_sendgrid_test,
                headers=lambda s: {"Authorization": f"Bearer {s['api_key']}"}, settings=COMMON,
                check_settings=_check(False)),
    ig.Provider("mailgun", "email", "Mailgun", "https://api.mailgun.net", ("api_key",),
                reads={"domain": "/v3/domains/{domain}", "bounces": "/v3/{domain}/bounces",
                       "complaints": "/v3/{domain}/complaints", "unsubscribes": "/v3/{domain}/unsubscribes"},
                writes={"send": "/v3/{domain}/messages"}, test=_mailgun_test,
                headers=_basic,
                settings=(*COMMON, "domain", "region"), check_settings=_mailgun_check, base_for=_mailgun_base),
):
    ig.register(_p)


# --- sending ----------------------------------------------------------------------------------------------------


def suppress(conn: sqlite3.Connection, tenant: str, address: str, reason: str = "unsubscribe", *,
             scope: str = "global", expires_at: str | None = None, source: str = "manual") -> None:  # fmt: skip
    """Put an address on the business's do-not-email list (kept as a hash). See `suppression` for reasons and scopes."""
    if not ADDRESS.fullmatch(address.strip()):
        raise MailError("not an email address")
    e = sup.entry(reason=reason, address=address, scope=scope, expires_at=expires_at, source=source)
    with conn:
        sup.put(conn, tenant, e)


def suppress_hash(conn: sqlite3.Connection, tenant: str, digest: str, reason: str, *, source: str = "manual",
                  address: str | None = None, metadata: Mapping[str, Any] | None = None) -> None:  # fmt: skip
    """The same, from the address's hash (or the address itself, when it is known). The caller commits."""
    if address is not None:
        sup.put(conn, tenant, sup.entry(reason=reason, address=address, source=source, metadata=metadata))
    else:
        sup.put(conn, tenant, sup.entry(reason=reason, digest=digest, source=source, metadata=metadata))


def domain_blocked(conn: sqlite3.Connection, tenant: str, address: str) -> bool:
    return any(conn.execute("SELECT 1 FROM email_domain_blocks WHERE tenant = ? AND domain_sha256 = ?",
                            (tenant, d)).fetchone() for d in _parents(address))  # fmt: skip


def answered_by_hand(conn: sqlite3.Connection, tenant: str, address: str) -> bool:
    """Whether a person recorded an answer from them on LinkedIn, by phone or by email (`outbound.by_hand`): it ends
    their emails."""
    return conn.execute("SELECT 1 FROM outreach_log WHERE tenant = ? AND to_sha256 = ? AND event IN ('replied', "
                        "'interested', 'not_interested', 'meeting', 'stop')",
                        (tenant, email_hash(address))).fetchone() is not None  # fmt: skip


def same_person_stopped(conn: sqlite3.Connection, tenant: str, address: str) -> bool:
    """Whether someone with the same phone number or LinkedIn page asked to stop, under any address: most likely this
    person in a later file. Two people who share a number count as one here, since the wrong guess can't be undone."""
    return conn.execute(
        "SELECT 1 FROM person_ids mine WHERE mine.tenant = ? AND mine.to_sha256 = ? AND (EXISTS (SELECT 1 FROM "
        "stopped_ids s WHERE s.tenant = mine.tenant AND s.kind = mine.kind AND s.id_sha256 = mine.id_sha256) OR "
        "EXISTS (SELECT 1 FROM person_ids other JOIN email_suppressions e ON e.tenant = other.tenant AND "
        "e.email_sha256 IN (other.to_sha256, other.list_sha256) WHERE other.tenant = mine.tenant AND "
        "other.kind = mine.kind AND other.id_sha256 = mine.id_sha256 AND e.scope = 'global' AND e.reason IN "
        "('unsubscribe', 'complaint', 'manual') AND (e.expires_at IS NULL OR e.expires_at > ?)))",
        (tenant, email_hash(address), sup.stamp(datetime.now(UTC)))).fetchone() is not None  # fmt: skip


def stopped_digests(conn: sqlite3.Connection) -> set[str]:
    """The hashes of every address, phone number and LinkedIn page of people who asked to stop or were erased, for any
    business in this database: for a check that sends nothing, where stopping one person too many costs nothing."""
    stop = ("e.scope = 'global' AND e.reason IN ('unsubscribe', 'complaint', 'manual') AND "
            "(e.expires_at IS NULL OR e.expires_at > :now)")  # fmt: skip
    return {r[0] for r in conn.execute(
        "SELECT id_sha256 FROM stopped_ids UNION SELECT e.email_sha256 FROM email_suppressions e WHERE "  # nosec B608
        f"{stop} UNION SELECT p.id_sha256 FROM person_ids p JOIN email_suppressions e ON e.tenant = p.tenant AND "
        f"e.email_sha256 IN (p.to_sha256, p.list_sha256) WHERE {stop}", {"now": sup.stamp(datetime.now(UTC))})}


SAME_PERSON = "someone with the same phone number or LinkedIn page asked to stop"


def _checks(conn: sqlite3.Connection, c: ig.Connection, m: Message, batch: Sequence[Message] = ()) -> str | None:
    """Why this message may not go out now, or None. `batch`: messages already chosen to go out before it, which
    count toward both limits."""
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", m.message_id):
        return "bad message id"
    if not ADDRESS.fullmatch(m.to) or "=?" in m.to:  # "=?...?=" is decoded in a header into another address
        return "bad recipient address"
    if not m.subject.strip() or len(m.subject) > MAX_SUBJECT or any(ch in m.subject for ch in "\r\n"):
        return "the subject must be one line of 1 to 200 characters"
    if not m.body.strip() or len(m.body) > MAX_BODY:
        return "the body must be 1 to 20,000 characters"
    if sup.blocked(conn, c.tenant, m.to, campaign=m.campaign, list_id=m.list_id):
        return "the recipient is on the do-not-email list"
    if same_person_stopped(conn, c.tenant, m.to):
        return SAME_PERSON
    if answered_by_hand(conn, c.tenant, m.to):
        return "the recipient already answered (recorded with make by-hand)"
    if domain_blocked(conn, c.tenant, m.to):
        return "the recipient's domain is on the do-not-email list"
    try:
        rfc822(m, c.settings)
    except ValueError:  # such as a line separator (U+2028) in the subject
        return "the message can't be built: a character in it isn't allowed in email"
    if why := _stopped(conn, c):
        return why
    if len(batch) >= _room(conn, c):
        return "today's sending limit is spent"
    company = company_hash(m.to)
    if company is None:
        return None
    since = (datetime.now(UTC) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    same = conn.execute("SELECT COUNT(*) AS n FROM email_sends WHERE tenant = ? AND to_domain_sha256 = ? AND status "
                        "IN (?, ?, ?, ?) AND at >= ?", (c.tenant, company, *SPENT, since)).fetchone()  # fmt: skip
    chosen = sum(company_hash(b.to) == company for b in batch)
    if same["n"] + chosen >= int(c.settings.get("domain_daily_limit", DOMAIN_DAILY_LIMIT)):
        return "the limit for the recipient's company in the last 24 hours is spent"
    return None


def _stopped(conn: sqlite3.Connection, c: ig.Connection) -> str | None:
    """Why this sender may send nothing at all right now, whoever it is to, or None."""
    paused = conn.execute("SELECT reason FROM email_pauses WHERE tenant = ?", (c.tenant,)).fetchone()
    if paused:  # for the whole business: switching provider doesn't get around it, the domain is the same
        return f"sending is paused: {paused['reason']}"
    if mode(c) == "live" and c.provider.name in LISTS and not _fresh(conn, c):
        return "the bounce lists are not read in the last 24 hours: run email-sync first"
    if mode(c) == "live" and c.provider.name not in LISTS and not _fresh(conn, c, OPT_OUTS_CHECKED):
        return ("the opt-out mailbox is not checked in the last 24 hours: record each opt-out (email-event "
                "unsubscribe), then run opt-outs-checked")
    return None


def _room(conn: sqlite3.Connection, c: ig.Connection) -> int:
    """How many more messages this sender may send today; below zero when the limit was lowered after they went."""
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    used = conn.execute("SELECT COUNT(*) AS n FROM email_sends WHERE tenant = ? AND provider = ? AND status IN "
                        "(?, ?, ?, ?) AND at >= ?", (c.tenant, c.provider.name, *SPENT, day)).fetchone()  # fmt: skip
    return int(c.settings.get("daily_limit", DAILY_LIMIT)) - int(used["n"])


LISTS = ("sendgrid", "mailgun")  # providers that keep bounce, complaint and opt-out lists GTM Stack can read


# Gmail and Outlook opt-outs land in the business's own opt-out mailbox, which GTM Stack doesn't read. A person
# records them, then marks the mailbox checked; a live sender needs that within 24 hours, inside Gmail's and Yahoo's
# two-day rule for honoring an opt-out.
OPT_OUTS_CHECKED = "opt-outs checked"
REPLIES_CHECKED = "replies checked"  # the same for replies, which no provider reports: follow-ups need it
BOUNCES_CHECKED = "bounces checked"  # and for Gmail and Outlook bounces: only the results per version need it
SYNCED = "email synced"
CUT_SHORT = "email lists cut short"  # a read that didn't reach the end of a list: no earlier read counts after it


def _fresh(conn: sqlite3.Connection, c: ig.Connection, event: str = SYNCED) -> bool:
    since = (datetime.now(UTC) - LISTS_FRESH).strftime("%Y-%m-%dT%H:%M:%SZ")
    last = conn.execute("SELECT event FROM integration_events WHERE tenant = ? AND provider = ? AND event IN (?, ?) "
                        "AND at >= ? ORDER BY rowid DESC LIMIT 1",
                        (c.tenant, c.provider.name, event, CUT_SHORT if event == SYNCED else event, since)).fetchone()
    return last is not None and last["event"] == event


# A message id is spent once it may have reached the provider. A preview, a "no" from the approver, or a call the
# provider clearly turned down (a 4xx other than a timeout) frees it, so the same message can go out later.
SPENT = ("sending", "unknown", "drafted", "sent")
FREE = ("previewed", "refused", "failed")
HANDLED = "this message was already handled"


class _Skipped(Exception):
    """A final check stopped this message after approval but before transport."""


def _claim(conn: sqlite3.Connection, c: ig.Connection, m: Message, how: str, status: str) -> bool:
    """Take the message id, or return False when it is already spent. The primary key makes this safe across
    workers: two runs racing for one id cannot both insert it."""
    try:
        with conn:
            if status == "sending":
                conn.execute("BEGIN IMMEDIATE")
                if why := _checks(conn, c, m):
                    raise _Skipped(why)
            conn.execute("DELETE FROM email_sends WHERE tenant = ? AND message_id = ? AND status IN (?, ?, ?)",
                         (c.tenant, m.message_id, *FREE))  # fmt: skip
            row = (c.tenant, m.message_id, c.provider.name, ig._now(), how, email_hash(m.to), company_hash(m.to),
                   status)
            conn.execute("INSERT INTO email_sends (tenant, message_id, provider, at, mode, to_sha256, "
                         "to_domain_sha256, status, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')", row)
    except sqlite3.IntegrityError:
        return False
    return True


def _update(conn: sqlite3.Connection, c: ig.Connection, m: Message, status: str, detail: str = "") -> None:
    with conn:
        conn.execute("UPDATE email_sends SET status = ?, detail = ? WHERE tenant = ? AND message_id = ?",
                     (status, detail[:200], c.tenant, m.message_id))  # fmt: skip


def _definite(err: Exception) -> bool:
    """The provider certainly did not take the message: a clear 4xx answer, or a failure before any call."""
    if isinstance(err, CallFailed):
        return 400 <= err.status < 500 and err.status != 408
    return isinstance(err, ig.IntegrationError)  # a failed sign-in: nothing was sent


@dataclass(frozen=True)
class Outcome:
    message_id: str
    status: str  # previewed | drafted | sent | refused | failed | unknown | skipped
    detail: str


class Mailer:
    """Sends through the business's enabled email provider (the best priority one; one sender at a time).
    `approve` is the person's yes for each draft or send; with no approver, nothing leaves in draft or live mode.
    While it waits, `pending` holds every word of the message and the logo's address, for the approver to show.
    `env` (default: the process environment) is read for `GTM_SENDING_MODE` on every send."""

    def __init__(self, conn: sqlite3.Connection, tenant: str, client: Callable[..., Client], *,
                 approve: Callable[[guard.Action], bool] | None = None,
                 env: Mapping[str, str] | None = None) -> None:  # fmt: skip
        on = ig.connections(conn, tenant, "email", enabled_only=True)
        if not on:
            raise ig.IntegrationError("no email provider is on")
        self.conn, self.connection, self._client_for, self.approve = conn, on[0], client, approve
        self.env = os.environ if env is None else env
        self._client: Client | None = None
        self.pending = ""

    def held(self) -> str | None:
        """Why nothing may be drafted or sent right now (the switch over all providers), or None."""
        switch = self.env.get("GTM_SENDING_MODE", "mock")
        if switch == "live":
            return None
        if switch == "mock":
            return "GTM_SENDING_MODE is not live (unset or mock: the kill switch)"
        return f"GTM_SENDING_MODE must be mock or live, not {switch!r}"

    @property
    def mode(self) -> str:
        return "preview" if self.held() else mode(self.connection)

    def replies_checked(self) -> bool:
        """Whether a person marked the replies recorded in the last 24 hours."""
        return _fresh(self.conn, self.connection, REPLIES_CHECKED)

    def check(self, m: Message, batch: Sequence[Message] = ()) -> str | None:
        """Why this message would not go out, or None; nothing is claimed or sent. `send` checks again."""
        return HANDLED if self.handled(m.message_id) else _checks(self.conn, self.connection, m, batch)

    def handled(self, message_id: str) -> bool:
        """Whether this message went out, or may have."""
        ids = (self.connection.tenant, message_id, *SPENT)
        return self.conn.execute("SELECT 1 FROM email_sends WHERE tenant = ? AND message_id = ? AND status IN "
                                 "(?, ?, ?, ?)", ids).fetchone() is not None  # fmt: skip

    def stopped(self) -> str | None:
        """Why nothing at all may go out right now, whoever it is to, or None."""
        return _stopped(self.conn, self.connection)

    def room(self) -> int:
        """How many more messages may go out today."""
        return _room(self.conn, self.connection)

    def send(self, m: Message) -> Outcome:
        c = self.connection
        if (why := _checks(self.conn, c, m)) is not None:
            return Outcome(m.message_id, "skipped", why)
        how = self.mode
        if how == "preview":
            if not _claim(self.conn, c, m, how, "previewed"):
                return Outcome(m.message_id, "skipped", "this message id was already handled")
            why = self.held() if mode(c) != "preview" else None
            return Outcome(m.message_id, "previewed",
                           f"{len(m.body)} characters, nothing sent" + (f" ({why})" if why else ""))
        claimed = False

        def reserve() -> None:
            nonlocal claimed
            if self.mode != how:
                raise _Skipped("sending mode changed during approval")
            try:
                claimed = _claim(self.conn, c, m, how, "sending")
            except sqlite3.OperationalError as exc:
                raise _Skipped("reservation unavailable, retry after checking the warehouse") from exc
            if not claimed:
                raise _Skipped("this message id was already handled")

        self.pending = preview_text(m, c.settings)
        try:
            if self._client is None:
                self._client = self._client_for(c, approve=self.approve, attempts=1)
            client = copy.copy(self._client)
            client.before_dispatch = reserve
            provider_id = SEND[c.provider.name](client, m, c.settings, how == "draft")
        except _Skipped as exc:
            return Outcome(m.message_id, "skipped", str(exc))
        except guard.GuardRefused:
            _claim(self.conn, c, m, how, "refused")
            return Outcome(m.message_id, "refused", "not approved by a person")
        except (CallFailed, ig.IntegrationError, OSError, ValueError) as err:  # ValueError: a reply that isn't JSON
            detail = (f"HTTP {err.status}" if isinstance(err, CallFailed) else
                      str(err) if isinstance(err, ig.IntegrationError) else type(err).__name__)  # fmt: skip
            status = "failed" if _definite(err) else "unknown"
            if claimed:
                _update(self.conn, c, m, status, detail + ("" if status == "failed" else ": may have been sent"))
            else:
                _claim(self.conn, c, m, how, "failed")
            return Outcome(m.message_id, status, detail)
        finally:
            self.pending = ""
        done = "drafted" if how == "draft" else "sent"
        _update(self.conn, c, m, done, provider_id)
        return Outcome(m.message_id, done, provider_id)


def emailed_since(conn: sqlite3.Connection, tenant: str, address: str, since: datetime) -> bool:
    """Whether this address may have been emailed since then, under any message id (one person can be two CRM
    contacts). `email-test` messages, which go to the sender itself, don't count."""
    return conn.execute("SELECT 1 FROM email_sends WHERE tenant = ? AND to_sha256 = ? AND status IN (?, ?, ?, ?) "
                        "AND at >= ? AND message_id NOT LIKE 'email-test.%'",
                        (tenant, email_hash(address), *SPENT, sup.stamp(since))).fetchone() is not None  # fmt: skip


def answered_since(conn: sqlite3.Connection, tenant: str, address: str, since: str) -> bool:
    """Whether a reply from this address (with or without its +tag), or a soft bounce of it, was recorded since the
    start of that day: the same kind is recorded once a day, so an earlier one that day may stand for a later one."""
    hashes = {email_hash(address), sup.email_digest(address)}
    return any(conn.execute("SELECT 1 FROM email_events WHERE tenant = ? AND to_sha256 = ? AND kind IN ('reply', "
                            "'bounce_soft') AND at >= ?", (tenant, h, since[:10])).fetchone() for h in hashes)


def sends(conn: sqlite3.Connection, tenant: str) -> list[dict[str, Any]]:
    """What was handled, in order, with recipients as hashes only."""
    return [dict(r) for r in conn.execute("SELECT at, message_id, provider, mode, status, detail FROM email_sends "
                                          "WHERE tenant = ? ORDER BY at, message_id", (tenant,))]  # fmt: skip


def _live_gate(conn: sqlite3.Connection, c: ig.Connection) -> str | None:
    others = [o.provider.name for o in ig.connections(conn, c.tenant, "email", enabled_only=True)
              if o.provider.name != c.provider.name]  # fmt: skip
    return f"turn off {others[0]} first: a business sends from one email provider at a time" if others else None


ig.ENABLE_GATES["email"] = _live_gate


def preview_text(m: Message, settings: Mapping[str, str]) -> str:
    """Every word the recipient would see, and the logo's address, for a person to read before approving."""
    return json.dumps({"from": _sender(settings), "subject": m.subject, "body": _text(m, settings),
                       "logo": settings.get("signature_logo", ""), "headers": _headers(settings)},
                      indent=2)  # fmt: skip

