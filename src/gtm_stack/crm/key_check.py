"""What a CRM key may do, asked of the CRM itself. A key is saved for the regular check (`cli/regular_check.py`), and
used by it, only when the CRM says it can't change anything: whoever gets hold of a saved key can do what the key can
do, whatever GTM Stack's own guard refuses.

    HubSpot     every scope the key has must be a read scope. HubSpot documents this answer for private apps only; a
                key it says nothing about is refused, never taken on trust
    Salesforce  the user it signs in as may not create, change or delete a company, contact, deal or lead. Salesforce
                has no read-only scope: a key can do what its user can

shortcut: in Salesforce only the four kinds of record GTM Stack reads are asked about, because every user may write some
of Salesforce's own; look at more when the regular check reads more.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Mapping

from gtm_stack import core as guard
from gtm_stack import crm
from gtm_stack.core.client import Monitor, Transport
from gtm_stack.crm import hubspot, salesforce

KEYS = {"hubspot": ("HUBSPOT_TOKEN",),
        "salesforce": ("SALESFORCE_INSTANCE_URL", "SALESFORCE_CLIENT_ID", "SALESFORCE_CLIENT_SECRET")}  # fmt: skip
KEY_SCOPES = "/oauth/v2/private-apps/get/access-token-info"
OBJECTS = salesforce.API.rsplit("/", 1)[0] + "/sobjects"
LOOKED_AT = {"Account": "companies", "Contact": "contacts", "Opportunity": "deals", "Lead": "leads"}
MAY = {"createable": "add", "updateable": "change", "deletable": "delete"}
HARMLESS = frozenset({"oauth"})  # HubSpot adds it to every app: the key may say who it belongs to


class KeyRefused(RuntimeError):
    """This key may not be kept. `can_write`: the CRM said it can change something; else the CRM could not be asked, or
    its answer doesn't say."""

    def __init__(self, message: str, *, can_write: bool) -> None:
        super().__init__(message)
        self.can_write = can_write


def only_reads(name: str, env: Mapping[str, str], *, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
               sleep: Callable[[float], None] = time.sleep) -> None:  # fmt: skip
    """Return when the CRM says that the key in `env` can only read; else `KeyRefused`."""
    keys = [env.get(k, "") for k in KEYS[name]]
    if not all(re.fullmatch(r"[!-~]+", k) for k in keys):
        raise KeyRefused("the key is missing, or has a space or an odd character in it", can_write=False)
    try:
        if name == "hubspot":
            _hubspot(keys[0], transport, audit, monitor, sleep)
        else:
            _salesforce(keys[0], keys[1], keys[2], transport, audit, monitor, sleep)
    except crm.ImportFailed as err:
        more = (" If it is a HubSpot service key, make a private app key with the same read scopes instead"
                if name == "hubspot" else "")  # fmt: skip
        raise KeyRefused(f"what this key may do could not be read ({err}).{more}", can_write=False) from None


def _few(what: list[str]) -> str:
    """Named in a message that a person reads on one screen."""
    return ", ".join(w[:60] for w in what[:3]) + (f" and {len(what) - 3} more" if len(what) > 3 else "")


def _hubspot(token: str, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
             sleep: Callable[[float], None]) -> None:  # fmt: skip
    client = crm.read_only_client("hubspot", hubspot.BASE_URL, {"key_scopes": KEY_SCOPES}, token, transport=transport,
                                  audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    said = crm.get_json(client, "key_scopes", KEY_SCOPES, None, "hubspot key", body={"tokenKey": token})
    scopes = crm.dig(said, "scopes")
    if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) for s in scopes):
        raise KeyRefused("HubSpot's answer doesn't say what this key may do", can_write=False)
    if more := sorted(s for s in scopes if not s.endswith(".read") and s not in HARMLESS):
        raise KeyRefused(f"this key can do more than read ({_few(more)}). Make one with read scopes only",
                         can_write=True)  # fmt: skip


def _salesforce(url: str, client_id: str, secret: str, transport: Transport, audit: guard.AuditSink, monitor: Monitor,
                sleep: Callable[[float], None]) -> None:  # fmt: skip
    token = salesforce.sign_in(url, client_id, secret, transport=transport, audit=audit, monitor=monitor, sleep=sleep)
    client = crm.read_only_client("salesforce", salesforce.instance(url), {"objects": OBJECTS}, token,
                                  transport=transport, audit=audit, monitor=monitor, sleep=sleep)  # fmt: skip
    said = crm.dig(crm.get_json(client, "objects", OBJECTS, None, "salesforce objects"), "sobjects")
    found = {o.get("name"): o for o in said if isinstance(o, dict)} if isinstance(said, list) else {}
    if "Account" not in found:
        raise KeyRefused("Salesforce's answer doesn't say what this key may do", can_write=False)
    can = []
    for name, plural in LOOKED_AT.items():
        if (o := found.get(name)) is None:  # hidden from this user, so it can't be changed either
            continue
        if any(not isinstance(o.get(k), bool) for k in MAY):
            raise KeyRefused(f"Salesforce's answer doesn't say what this key may do with {plural}", can_write=False)
        can += [f"{word} {plural}" for k, word in MAY.items() if o[k]]
    if can:
        raise KeyRefused(f"the user this key signs in as can {_few(can)}. Give that user Read only",
                         can_write=True)  # fmt: skip
