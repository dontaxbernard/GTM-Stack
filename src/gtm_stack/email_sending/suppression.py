"""The do-not-email list: one row per address and scope, kept as hashes, exported and imported as JSON lines.

Each line of an export is one entry, keys in this order:

    email_sha256    SHA-256 of the address lowercased, with any +tag removed (jane+news@acme.example -> jane@...)
    domain_sha256   SHA-256 of its domain lowercased, with a leading www. removed; null when only the hash is known
    reason          hard_bounce | soft_bounce | complaint | unsubscribe | manual
    scope           global | list:<id> | campaign:<id>
    expires_at      ISO 8601 UTC, or null for never
    source          the tool it came from (sendgrid, mailbox-file, ...) or manual
    timestamp       when it was added, ISO 8601 UTC
    metadata        a JSON object of non-personal detail, such as the bounce code or the provider's event id

An import takes the same lines, and also plain `email` and `domain` in place of the hashes: they are hashed on
arrival and never stored. Opt-outs, complaints and hard bounces are always global and never expire, because an
opt-out covers every email from the sender; an import that scopes or dates one is refused. An import never weakens
an entry: a permanent reason replaces anything, and between two soft entries the later expiry (or never) wins.
Export, import into an empty list, export again: the two files are byte-identical.

A send is checked against both the +tag-free hash and the plain lowercased hash, so entries recorded before +tags
were removed still match. Removing the tag can only stop more mail (jane@ and jane+news@ count as one person),
never let one through.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from gtm_stack import connections as ig

REASONS = ("hard_bounce", "soft_bounce", "complaint", "unsubscribe", "manual")
PERMANENT = frozenset({"hard_bounce", "complaint", "unsubscribe"})
FIELDS = ("email_sha256", "domain_sha256", "reason", "scope", "expires_at", "source", "timestamp", "metadata")
SCOPE = re.compile(r"global|(list|campaign):[A-Za-z0-9._:-]{1,64}")
SOURCE = re.compile(r"[a-z0-9_.-]{1,40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})+")
MAX_METADATA = 1000


class SuppressionError(ig.IntegrationError):
    """An entry was refused. The message names the line and the field, never an address."""


def normalize_email(address: str) -> str:
    """Lowercased, with any +tag removed from the local part."""
    local, _, domain = address.strip().lower().rpartition("@")
    base = local.split("+", 1)[0]
    return f"{base or local}@{domain}"


def normalize_domain(domain: str) -> str:
    """Lowercased, with a leading www. removed. Takes an address or a bare domain."""
    d = domain.strip().lower().rsplit("@", 1)[-1]
    return d[4:] if d.startswith("www.") else d


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def email_digest(address: str) -> str:
    return _sha(normalize_email(address))


def domain_digest(address_or_domain: str) -> str:
    return _sha(normalize_domain(address_or_domain))


def match_digests(address: str) -> tuple[str, ...]:
    """The hashes a send to this address is checked against: +tag-free, and as recorded before tags were removed."""
    plain = _sha(address.strip().lower())
    norm = email_digest(address)
    return (norm,) if norm == plain else (norm, plain)


def stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _time(value: Any, what: str) -> str:
    if not isinstance(value, str):
        raise SuppressionError(f"{what} must be an ISO 8601 time")
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SuppressionError(f"{what} must be an ISO 8601 time") from None
    if at.tzinfo is None:
        raise SuppressionError(f"{what} needs a time zone, such as Z")
    try:
        return stamp(at)
    except OverflowError:  # year 1 or 9999 pushed out of range by its zone offset
        raise SuppressionError(f"{what} is out of range") from None


def _metadata(value: Any) -> str:
    if not isinstance(value, Mapping):
        raise SuppressionError("metadata must be a JSON object")
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if len(text) > MAX_METADATA:
        raise SuppressionError(f"metadata must be at most {MAX_METADATA} characters")
    if "@" in text:  # no addresses, of the recipient or anyone else
        raise SuppressionError("metadata may not hold an email address")
    return text


@dataclass(frozen=True)
class Entry:
    email_sha256: str
    domain_sha256: str | None
    reason: str
    scope: str = "global"
    expires_at: str | None = None
    source: str = "manual"
    timestamp: str = ""
    metadata: str = "{}"

    def __post_init__(self) -> None:
        if not DIGEST.fullmatch(self.email_sha256):
            raise SuppressionError("email_sha256 must be a lowercase SHA-256 hex digest")
        if self.domain_sha256 is not None and not DIGEST.fullmatch(self.domain_sha256):
            raise SuppressionError("domain_sha256 must be a lowercase SHA-256 hex digest or null")
        if self.reason not in REASONS:
            raise SuppressionError(f"reason must be one of {', '.join(REASONS)}")
        if not SCOPE.fullmatch(self.scope):
            raise SuppressionError("scope must be global, list:<id> or campaign:<id>")
        if not SOURCE.fullmatch(self.source):
            raise SuppressionError("source must be 1 to 40 of a-z, 0-9, _ . -")
        if self.reason in PERMANENT and (self.scope != "global" or self.expires_at is not None):
            raise SuppressionError(f"{self.reason} is always global and never expires")


def entry(*, reason: str, address: str | None = None, digest: str | None = None, scope: str = "global",
          expires_at: str | None = None, source: str = "manual", at: datetime | None = None,
          metadata: Mapping[str, Any] | None = None) -> Entry:  # fmt: skip
    """An entry from an address (hashed here) or from its hash alone, when that is all GTM Stack holds."""
    if address is not None:
        if not ADDRESS.fullmatch(address.strip()):
            raise SuppressionError("not an email address")
        digest, dom = email_digest(address), domain_digest(address)
    elif digest is None:
        raise SuppressionError("an entry needs the address or its hash")
    else:
        dom = None
    return Entry(digest, dom, reason, scope, None if expires_at is None else _time(expires_at, "expires_at"),
                 source, stamp(at or datetime.now(UTC)), _metadata(metadata or {}))  # fmt: skip


def put(conn: sqlite3.Connection, tenant: str, e: Entry) -> str:
    """Add or merge one entry; 'added', 'merged' or 'unchanged'. The caller commits. Never weakens an entry."""
    old = conn.execute("SELECT * FROM email_suppressions WHERE tenant = ? AND email_sha256 = ? AND scope = ?",
                       (tenant, e.email_sha256, e.scope)).fetchone()  # fmt: skip
    if old is not None:
        if old["reason"] in PERMANENT and e.reason not in PERMANENT:
            return "unchanged"
        if e.reason not in PERMANENT and old["reason"] not in PERMANENT:
            ends = (old["expires_at"], e.expires_at)
            e = Entry(e.email_sha256, e.domain_sha256 or old["domain_sha256"], e.reason, e.scope,
                      None if None in ends else max(str(x) for x in ends), e.source, e.timestamp, e.metadata)
        else:
            e = Entry(e.email_sha256, e.domain_sha256 or old["domain_sha256"], e.reason, e.scope, e.expires_at,
                      e.source, e.timestamp, e.metadata)  # fmt: skip
        if tuple(old[f] for f in ("domain_sha256", "reason", "expires_at", "source", "at", "metadata")) == (
                e.domain_sha256, e.reason, e.expires_at, e.source, e.timestamp, e.metadata):  # fmt: skip
            return "unchanged"
        conn.execute("DELETE FROM email_suppressions WHERE tenant = ? AND email_sha256 = ? AND scope = ?",
                     (tenant, e.email_sha256, e.scope))  # fmt: skip
    conn.execute("INSERT INTO email_suppressions (tenant, email_sha256, domain_sha256, reason, scope, expires_at, "
                 "source, at, metadata) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (tenant, e.email_sha256, e.domain_sha256, e.reason, e.scope, e.expires_at, e.source, e.timestamp,
                  e.metadata))  # fmt: skip
    return "added" if old is None else "merged"


def blocked(conn: sqlite3.Connection, tenant: str, address: str, *, campaign: str = "", list_id: str = "",
            now: datetime | None = None) -> bool:  # fmt: skip
    """Whether an entry stops this send: global, or for its campaign or list, and not expired."""
    scopes = ["global", *([f"campaign:{campaign}"] if campaign else []), *([f"list:{list_id}"] if list_id else [])]
    digests = match_digests(address)
    when = stamp(now or datetime.now(UTC))
    # Only placeholders are built into the string; every value is bound.
    sql = (f"SELECT 1 FROM email_suppressions WHERE tenant = ? AND email_sha256 IN ({', '.join('?' * len(digests))}) "
           f"AND scope IN ({', '.join('?' * len(scopes))}) AND (expires_at IS NULL OR expires_at > ?)")  # nosec B608
    return conn.execute(sql, (tenant, *digests, *scopes, when)).fetchone() is not None


def export(conn: sqlite3.Connection, tenant: str) -> str:
    """Every entry as JSON lines, sorted by hash and scope."""
    rows = conn.execute("SELECT * FROM email_suppressions WHERE tenant = ? ORDER BY email_sha256, scope", (tenant,))
    lines = []
    for r in rows:
        obj = {"email_sha256": r["email_sha256"], "domain_sha256": r["domain_sha256"], "reason": r["reason"],
               "scope": r["scope"], "expires_at": r["expires_at"], "source": r["source"], "timestamp": r["at"],
               "metadata": json.loads(r["metadata"])}  # fmt: skip
        lines.append(json.dumps(obj, separators=(",", ":"), ensure_ascii=True) + "\n")
    return "".join(lines)


def parse(lines: Iterable[str]) -> list[Entry]:
    """Every line checked before any is taken; the first bad one is refused with its line number."""
    out = []
    for n, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            out.append(_entry(line))
        except SuppressionError as err:
            raise SuppressionError(f"line {n}: {err}") from None
    return out


def _entry(line: str) -> Entry:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        raise SuppressionError("not a JSON object") from None
    if not isinstance(obj, dict):
        raise SuppressionError("not a JSON object")
    extra = set(obj) - {*FIELDS, "email", "domain"}
    if extra:
        raise SuppressionError(f"unknown field {sorted(extra)[0]!r}")
    email, domain = obj.get("email"), obj.get("domain")
    digest: Any
    dom: Any
    if email is not None and "email_sha256" in obj:
        raise SuppressionError("give email or email_sha256, not both")
    if domain is not None and "domain_sha256" in obj:
        raise SuppressionError("give domain or domain_sha256, not both")
    for key in ("reason", "scope", "source"):
        if key in obj and not isinstance(obj[key], str):
            raise SuppressionError(f"{key} must be text")
    if email is not None:
        if not isinstance(email, str) or not ADDRESS.fullmatch(email.strip()):
            raise SuppressionError("email is not an email address")
        digest, dom = email_digest(email), domain_digest(email)
    else:
        digest, dom = obj.get("email_sha256"), obj.get("domain_sha256")
        if not isinstance(digest, str):
            raise SuppressionError("each line needs email or email_sha256")
    if domain is not None:
        if not isinstance(domain, str) or not ADDRESS.fullmatch(f"x@{normalize_domain(domain)}"):
            raise SuppressionError("domain is not a domain")
        dom = domain_digest(domain)
    if dom is not None and not isinstance(dom, str):
        raise SuppressionError("domain_sha256 must be a lowercase SHA-256 hex digest or null")
    expires = obj.get("expires_at")
    return Entry(digest, dom, obj.get("reason", ""), obj.get("scope", "global"),
                 None if expires is None else _time(expires, "expires_at"), obj.get("source", "import"),
                 _time(obj.get("timestamp", stamp(datetime.now(UTC))), "timestamp"),
                 _metadata(obj.get("metadata", {})))  # fmt: skip


def load(conn: sqlite3.Connection, tenant: str, text: str) -> dict[str, int]:
    """Import JSON lines, all or nothing. Counts of entries added, merged and left unchanged."""
    entries = parse(text.splitlines())
    counts = dict.fromkeys(("added", "merged", "unchanged"), 0)
    with conn:
        for e in entries:
            counts[put(conn, tenant, e)] += 1
    return counts
