"""Check a sending domain's public DNS before any live send: MX, SPF, DKIM and DMARC.

The records are read on the business's own computer (`make dns-check`, which runs `dig`) and saved as lines of
`name TYPE value`; this module only reads that file, so it needs no network and no new outside service. Each check is
`pass`, `warn` or `fail`, with the fix in words. A `fail` means mail from the domain would fail authentication, so
it lands in spam or is refused.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

# Per sending platform: what its SPF include must name, and the DKIM selectors it publishes (any one is enough).
SENDERS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "gmail": ("_spf.google.com", ("google",)),
    "outlook": ("spf.protection.outlook.com", ("selector1", "selector2")),
    "sendgrid": ("sendgrid.net", ("s1", "s2")),
    "mailgun": ("mailgun.org", ("mx", "k1", "smtp", "pic", "krs")),
}
SPF_LOOKUP_LIMIT = 10  # RFC 7208: more DNS lookups than this and receivers treat SPF as a permanent error


@dataclass(frozen=True)
class Check:
    name: str
    status: str  # pass | warn | fail
    detail: str


def _unquote(value: str) -> str:
    """`dig +short` prints a TXT record as one or more quoted strings; a long record is split. Join them."""
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', value)
    return "".join(parts) if parts else value.strip()


def parse(text: str) -> dict[tuple[str, str], list[str]]:
    """Lines of `name TYPE value` -> {(name, TYPE): [values]}. Names lose case and a trailing dot."""
    out: dict[tuple[str, str], list[str]] = {}
    for line in text.splitlines():
        bits = line.strip().split(None, 2)
        if len(bits) < 3:
            continue  # a query with no answer
        name, kind, value = bits[0].lower().rstrip("."), bits[1].upper(), bits[2]
        out.setdefault((name, kind), []).append(_unquote(value) if kind == "TXT" else value.strip().rstrip("."))
    return out


def _spf(domain: str, records: Mapping[tuple[str, str], list[str]], include: str) -> list[Check]:
    found = [v for v in records.get((domain, "TXT"), []) if v.lower().startswith("v=spf1")]
    if not found:
        return [Check("spf", "fail", f"no SPF record: add TXT at {domain}: v=spf1 include:{include} ~all")]
    if len(found) > 1:
        return [Check("spf", "fail", f"{len(found)} SPF records; receivers reject all of them: merge them into one")]
    terms = found[0].lower().split()[1:]
    checks = []
    if f"include:{include}" in terms:
        checks.append(Check("spf sender", "pass", f"SPF includes {include}"))
    else:
        checks.append(Check("spf sender", "fail", f"SPF doesn't cover the sender: add include:{include} before the "
                                                  "final ~all"))  # fmt: skip
    last = terms[-1] if terms else ""
    if last in ("-all", "~all"):
        checks.append(Check("spf ending", "pass", f"SPF ends with {last}"))
    elif last.startswith("redirect="):
        checks.append(Check("spf ending", "pass", "SPF hands off with redirect="))
    else:
        checks.append(Check("spf ending", "fail", "SPF must end with ~all or -all, or anyone may send as you"))
    lookups = sum(1 for t in terms if re.match(r"^[+~?-]?(include:|a\b|a:|mx\b|mx:|ptr|exists:|redirect=)", t))
    if lookups > SPF_LOOKUP_LIMIT:
        checks.append(Check("spf lookups", "fail", f"{lookups} DNS lookups, over the limit of {SPF_LOOKUP_LIMIT}: "
                                                   "drop includes you don't send through"))  # fmt: skip
    else:
        checks.append(Check("spf lookups", "pass", f"{lookups} top-level lookups (limit {SPF_LOOKUP_LIMIT}; "
                                                   "nested includes count too)"))  # fmt: skip
    return checks


def _dkim(domain: str, records: Mapping[tuple[str, str], list[str]], selectors: tuple[str, ...]) -> Check:
    for sel in selectors:
        name = f"{sel}._domainkey.{domain}"
        if records.get((name, "CNAME")):
            return Check("dkim", "pass", f"DKIM selector {sel} points to the sender")
        for value in records.get((name, "TXT"), []):
            key = re.search(r"(?:^|;)\s*p=([^;\s]*)", value)
            if "v=dkim1" in value.lower().replace(" ", "") and key and key.group(1):
                return Check("dkim", "pass", f"DKIM key published at selector {sel}")
            if key is not None and not key.group(1):
                return Check("dkim", "fail", f"DKIM selector {sel} has an empty key (revoked): publish a new one")
    return Check("dkim", "fail", f"no DKIM key at {' or '.join(selectors)}: turn on DKIM in the sending platform's "
                                 "admin and add the record it shows")  # fmt: skip


def _dmarc(domain: str, records: Mapping[tuple[str, str], list[str]]) -> list[Check]:
    found = [v for v in records.get((f"_dmarc.{domain}", "TXT"), []) if v.lower().startswith("v=dmarc1")]
    if len(found) != 1:
        why = "no DMARC record" if not found else f"{len(found)} DMARC records (receivers ignore all of them)"
        return [Check("dmarc", "fail", f"{why}: keep one TXT at _dmarc.{domain}: v=DMARC1; p=none; "
                                       f"rua=mailto:<a mailbox you read>")]  # fmt: skip
    tags = dict(re.findall(r"(\w+)\s*=\s*([^;]*)", found[0].lower()))
    policy = tags.get("p", "").strip()
    checks = []
    if policy in ("quarantine", "reject"):
        checks.append(Check("dmarc", "pass", f"DMARC policy {policy}"))
    elif policy == "none":
        checks.append(Check("dmarc", "warn", "DMARC is monitoring only (p=none): move to quarantine after two weeks "
                                             "of clean reports"))  # fmt: skip
    else:
        checks.append(Check("dmarc", "fail", "DMARC has no valid p= policy: use p=none, quarantine or reject"))
    if "rua" in tags:
        checks.append(Check("dmarc reports", "pass", "DMARC reports are sent to a mailbox"))
    else:
        checks.append(Check("dmarc reports", "warn", "no rua= address, so nobody sees DMARC reports"))
    return checks


def check(domain: str, records: Mapping[tuple[str, str], list[str]], sender: str) -> list[Check]:
    """Every check for `domain` sending through `sender` (gmail, outlook, sendgrid or mailgun)."""
    domain = domain.lower().rstrip(".")
    include, selectors = SENDERS[sender]
    mx = records.get((domain, "MX"), [])
    checks = [Check("mx", "pass", f"{len(mx)} MX records, so replies and bounces arrive") if mx else
              Check("mx", "fail", "no MX record: replies and bounces have nowhere to go")]  # fmt: skip
    return checks + _spf(domain, records, include) + [_dkim(domain, records, selectors)] + _dmarc(domain, records)


def passed(checks: list[Check]) -> bool:
    return all(c.status != "fail" for c in checks)
