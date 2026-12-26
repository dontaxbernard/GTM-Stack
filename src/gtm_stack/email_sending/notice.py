"""Email to the business's own people: the regular check's summary (`cli/regular_check.py`), never a prospect.

It goes through the business's connected mailbox, as everything does, but it is no outreach: no footer, no signature,
no sending limit, and it isn't counted in the campaigns' numbers. So who may get one is checked here, each time: an
address on the same company domain as the sender. With a sender at a webmail provider, where strangers share the
domain, only the sender's own address.

What still stops one: the kill switch (`GTM_SENDING_MODE`), a provider that isn't in live mode, a pause, and the
do-not-email list. The yes for it is a person's standing yes for these addresses, given when they set the check up.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence

from gtm_stack import connections as ig
from gtm_stack import core as guard
from gtm_stack.core.client import CallFailed, Client
from gtm_stack.email_sending import (
    ADDRESS,
    SEND,
    SIGNATURE,
    Mailer,
    MailError,
    Message,
    definite,
    domain_blocked,
    mode,
)
from gtm_stack.email_sending import suppression as sup
from gtm_stack.quality.dedupe import base_domain

MOST = 5  # people who get one


def sender(conn: sqlite3.Connection, tenant: str) -> ig.Connection:
    """The mailbox it goes out from."""
    on = ig.connections(conn, tenant, "email", enabled_only=True)
    if not on:
        raise MailError("no email account is connected and turned on")
    if mode(on[0]) != "live":
        raise MailError("the connected email account is not set to send")
    return on[0]


def check(conn: sqlite3.Connection, c: ig.Connection, to: Sequence[str]) -> None:
    """Refuse, with which one and why, unless every address is one of the business's own people."""
    if not 1 <= len(to) <= MOST:
        raise MailError(f"give 1 to {MOST} addresses")
    own = c.settings["from"].lower()
    company = base_domain(own.rsplit("@", 1)[1])
    for i, address in enumerate((a.lower() for a in to), 1):
        if not ADDRESS.fullmatch(address) or "=?" in address:
            raise MailError(f"address {i} is not an email address")
        if address != own and (company is None or base_domain(address.rsplit("@", 1)[1]) != company):
            raise MailError(f"address {i} is not at your own company, and the summary goes to your own people only")
        if sup.blocked(conn, c.tenant, address) or domain_blocked(conn, c.tenant, address):
            raise MailError(f"address {i} is on the do-not-email list")


def send(conn: sqlite3.Connection, tenant: str, to: Sequence[str], subject: str, body: str, *,
         client: Callable[..., Client], env: Mapping[str, str], said_yes_to: str) -> tuple[list[str], int]:  # fmt: skip
    """Send it to each of them, one email a person. Returns those it was not sent to, and how many may not have got it.
    `said_yes_to`: the sender the person was shown when they said yes; another one needs a new yes."""
    c = sender(conn, tenant)
    if c.settings["from"].lower() != said_yes_to.lower():
        raise MailError("the connected email account changed, so set the summary up again")
    check(conn, c, to)
    if why := Mailer(conn, tenant, client, env=env).held():
        raise MailError(why)
    if conn.execute("SELECT 1 FROM email_pauses WHERE tenant = ?", (tenant,)).fetchone():
        raise MailError("sending is paused")
    settings = {k: v for k, v in c.settings.items() if k not in SIGNATURE} | {"mode": "preview"}  # so no footer
    wire = client(c, approve=guard.approver(["send"], len(to)), attempts=1)
    missed: list[str] = []
    unsure = 0
    for address in to:
        try:
            SEND[c.provider.name](wire, Message("regular-check", address, subject, body), settings, False)
        except (CallFailed, OSError, ValueError) as err:  # ValueError: a reply that isn't JSON
            if definite(err):
                missed.append(address)
            else:
                unsure += 1
    return missed, unsure
