"""Data quality: find duplicate accounts and propose merges. Nothing is written without a person's yes.

Accounts are grouped by base domain. In each group the record with the most source systems survives, and
every other record is a duplicate of it. A duplicate whose name differs from the survivor's is flagged for
review, because a company sharing a domain may be a separate customer.
"""

from __future__ import annotations

import functools
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

from email_validator import EmailNotValidError, validate_email

from gtm_stack import core as guard
from gtm_stack.quality import checks as dq

POLICY = guard.Policy(reads={}, writes={"crm": frozenset({"merge_accounts"})})

# What each kind means, written into the merge plan for the person reading it. The names follow the answer key.
KINDS = {
    "spelling": "same name after case, spacing, punctuation and legal form, same domain: safe to merge once approved",
    "domain_alias": "same name, domain differs only below the base domain: safe to merge once approved",
    "subsidiary": "different or missing name, or legal form, on the same base domain: may be a separate company, so it "
                  "needs review",
    "cross_domain": "same name on a different base domain (a country domain or a new one): may be a separate "
                    "company with the same name, so it needs review",
    "near_name": "nearly the same name, and domains that differ only in their ending: may be a typing mistake, so it "
                 "needs review",
    "no_domain": "same name, one record has no usable domain: needs review",
}


@dataclass(frozen=True)
class Match:
    duplicate_id: str
    survivor_id: str
    kind: str  # one of KINDS
    action: str  # "safe" | "needs_review"

    def key(self) -> str:
        """Same format as the sample data's answer key."""
        return f"{self.duplicate_id}>{self.survivor_id}:{self.kind}"


@dataclass(frozen=True)
class Result:
    matches: tuple[Match, ...]
    already_merged: int
    unusable: int


# shortcut: one run's sites are remembered up to 131,072 (about 25 MB). A cache smaller than the list holds nothing at
# all, since the list is read from top to bottom each time; raise it for a CRM with more companies than that.
@functools.lru_cache(maxsize=2**17)
def ascii_host(host: str) -> str:
    """One spelling per domain: lower case, no trailing dot, and an international name in its `xn--` form
    ("Bücher.de." -> "xn--bcher-kva.de"). It encodes the way inbound's address check does (email_validator, IDNA
    2008), so `faß.de` stays `xn--fa-hia.de` on both sides and is never read as the different domain `fass.de`.
    A host that isn't a valid domain (an empty or over-long label, an underscore) is returned lower-cased as is."""
    host = host.strip().lower().rstrip(".")
    try:
        return validate_email(f"x@{host}", check_deliverability=False, test_environment=True).ascii_domain.lower()
    except EmailNotValidError:
        return host


def _host(domain: object) -> str | None:
    """Lower-case host from a domain, a website URL or an address ("https://www.Acme.com/x", "info@acme.example")."""
    if not isinstance(domain, str):
        return None
    host = domain.strip().lower()
    host = host.rsplit("@", 1)[-1].split("://", 1)[-1]
    host = ascii_host(host.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].split(":", 1)[0])
    return host if "." in host else None


# shortcut: the common two-label public suffixes only, not the full Public Suffix List (not in the standard
# library); add a suffix here when a real CRM shows one, or vendor the list if many appear.
TWO_LABEL_SUFFIXES = frozenset([
    "ac.uk", "co.uk", "gov.uk", "org.uk", "ltd.uk", "plc.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp",
    "co.kr", "co.in", "co.il", "co.za", "com.br", "com.mx", "com.ar", "com.sg", "com.hk", "com.cn", "com.tr",
    "com.tw",
])  # fmt: skip
# Second-level labels a country uses like a top-level domain ("acme.com.pl", "foo.co.ke"), for suffixes not listed.
GENERIC_SECOND_LEVEL = frozenset(["com", "co", "net", "org", "gov", "edu", "ac", "or", "ne", "go", "gob", "nic"])
# Hosting platforms that give each customer a subdomain: the registrable part is one label deeper, so two shops on
# myshopify.com are two companies, not a parent and its subsidiary.
PLATFORM_SUFFIXES = frozenset([
    "myshopify.com", "github.io", "gitlab.io", "wixsite.com", "herokuapp.com", "vercel.app", "netlify.app",
    "pages.dev", "workers.dev", "web.app", "firebaseapp.com", "appspot.com", "azurewebsites.net", "webflow.io",
    "squarespace.com", "wordpress.com", "blogspot.com", "substack.com", "notion.site", "framer.website",
    "carrd.co", "weebly.com", "godaddysites.com", "hubspotpagebuilder.com", "onrender.com", "fly.dev",
])  # fmt: skip
# Domains many unrelated accounts share (webmail): grouping on them would merge strangers, so they never group.
SHARED_DOMAINS = frozenset([
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.de", "yandex.ru",
    "mail.ru", "qq.com", "163.com", "126.com", "naver.com", "ymail.com", "rocketmail.com", "mac.com", "mail.com",
    "zohomail.com", "fastmail.com", "hey.com", "pm.me", "web.de", "t-online.de", "yandex.com", "yahoo.co.uk",
    "hotmail.co.uk", "yahoo.com.mx", "yahoo.ca", "yahoo.fr", "hotmail.fr", "hotmail.es", "outlook.es", "live.com.mx",
    # Internet providers whose customers write from the provider's own domain.
    "comcast.net", "verizon.net", "att.net", "sbcglobal.net", "bellsouth.net", "pacbell.net", "cox.net", "charter.net",
    "earthlink.net", "optonline.net", "frontiernet.net", "windstream.net", "centurylink.net", "juno.com", "netzero.net",
    "rr.com", "suddenlink.net", "roadrunner.com", "btinternet.com", "virginmedia.com", "orange.fr",
    "wanadoo.fr", "free.fr", "laposte.net", "libero.it", "shaw.ca", "sympatico.ca", "telus.net", "bigpond.com",
    "prodigy.net.mx",
])  # fmt: skip


def base_domain(domain: object) -> str | None:
    """The registrable domain (`eu.acme.co.uk` -> `acme.co.uk`), or None for an empty, non-text or dotless domain
    or a shared webmail domain."""
    host = _host(domain)
    if host is None:
        return None
    labels = host.split(".")
    suffix = ".".join(labels[-2:])
    public = suffix in TWO_LABEL_SUFFIXES or suffix in PLATFORM_SUFFIXES or (
        labels[-2] in GENERIC_SECOND_LEVEL and len(labels[-1]) == 2)  # com.pl, co.ke: a country's own "com"
    n = 3 if public and len(labels) > 2 else 2
    base = ".".join(labels[-n:])
    return None if base in SHARED_DOMAINS else base


def _sources(value: object) -> int | None:
    try:
        parsed = json.loads(value) if isinstance(value, str) else None
    except json.JSONDecodeError:
        return None
    return len(parsed) if isinstance(parsed, dict) else None


# Legal-form words dropped from the end of a name before comparing ("Globex Corp." = "Globex Corporation"). Only
# forms that say nothing about which entity it is; country forms (GmbH, AG, SA, BV, Pty, plc) are kept, because
# "Siemens AG" and "Siemens SA" are different companies, and so are words like "Holdings" or "Group".
LEGAL_SUFFIXES = frozenset(["inc", "incorporated", "corp", "corporation", "co", "company", "llc", "ltd", "limited"])


def split_name(value: object) -> tuple[str, str]:
    """(name, legal form): case, spacing, punctuation and "&" do not count, and a trailing legal form is split off."""
    text = unicodedata.normalize("NFC", str(value))  # an accent typed on its own is no space
    words = re.sub(r"[^\w\s]", " ", text.casefold().replace("&", " and ")).split()
    form = ""
    if len(words) > 1 and words[-1] in LEGAL_SUFFIXES:
        form = {"incorporated": "inc", "corporation": "corp", "company": "co", "limited": "ltd"}.get(words[-1],
                                                                                                   words[-1])
        words.pop()
    return " ".join(words), form


def same_name(a: object, b: object) -> bool:
    """One name with or without its legal form ("Initech LLC" = "Initech"). Two different forms ("Acme Inc" and
    "Acme Ltd") may be two legal entities with their own billing, so they are not the same name, and nor are two
    missing ones."""
    (name_a, form_a), (name_b, form_b) = split_name(a), split_name(b)
    return bool(name_a) and name_a == name_b and (form_a == form_b or not form_a or not form_b)


Rank = tuple[int, int, int, int]
Weight = Mapping[str, tuple[int, ...]]  # up to three numbers; one left out is 0


def _rank(sources: int, row: Mapping[str, Any], weight: Weight | None) -> Rank:
    """Sorts the record to keep first: most source systems, then the heaviest."""
    first, second, third = (*(weight or {}).get(row["account_id"], ()), 0, 0, 0)[:3]
    return -sources, -first, -second, -third


def find_duplicates(accounts: Sequence[Mapping[str, Any]],
                    weight: Weight | None = None) -> Result:  # fmt: skip
    """Two passes. First by base domain. Then by name, across what the first pass left apart: one survivor per
    domain, and records with no usable domain. A name match never merges on its own: it is always for review.
    `weight` (by account id) picks the record to keep among those with equally many source systems, heaviest first."""
    # shortcut: parent and child accounts on one domain are matched (as `subsidiary`, needs review), and a renamed
    # company on a new domain is not found; add source-id matching next.
    groups: dict[str, list[tuple[Rank, Mapping[str, Any]]]] = defaultdict(list)
    no_domain: list[tuple[Rank, Mapping[str, Any]]] = []
    merged = unusable = 0
    for row in accounts:
        if row.get("merged_into"):
            merged += 1
            continue
        key, sources = base_domain(row.get("domain")), _sources(row.get("source_ids"))
        if key is None or sources is None:
            unusable += 1
            if sources is not None and split_name(row.get("name"))[0]:
                no_domain.append((_rank(sources, row, weight), row))
            continue
        groups[key].append((_rank(sources, row, weight), row))
    matches = []
    for members in groups.values():
        # shortcut: "most source systems, then heaviest" stands in for "best record", and ties use plain string order
        # (acc-10 before acc-2); add recency if reviewers often pick the other record.
        members.sort(key=lambda m: (m[0], m[1]["account_id"]))
        names = [split_name(row.get("name")) for _, row in members]
        forms: dict[str, set[str]] = defaultdict(set)
        for name, form in names:
            forms[name] |= {form} - {""}
        first: dict[tuple[str, str], Mapping[str, Any]] = {}  # the record to keep per company name on this domain
        for (_, row), (name, form) in zip(members, names, strict=True):
            # shortcut: names match through case, spacing, punctuation and legal form only, so a real typo is
            # reported as `subsidiary` (needs review, never safe); add an edit-distance check if reviewers see many.
            # With two legal forms here ("Acme Inc" and "Acme Ltd"), a bare "Acme" could be either: no safe merge.
            company = (name, form if len(forms[name]) > 1 else "")
            keep = first.get(company) if name else None  # a missing name is never the same name
            if keep is not None:
                kind = "spelling" if _host(row["domain"]) == _host(keep["domain"]) else "domain_alias"
                matches.append(Match(row["account_id"], keep["account_id"], kind, "safe"))
                continue
            first[company] = row
            if row is not members[0][1]:
                matches.append(Match(row["account_id"], members[0][1]["account_id"], "subsidiary", "needs_review"))
    survivors = [members[0] for members in groups.values()]
    matches += _by_name(survivors, "cross_domain") + _by_name(survivors + no_domain, "no_domain", only=no_domain)
    matches += _near(survivors, {m.duplicate_id for m in matches})
    return Result(tuple(sorted(matches, key=lambda m: m.duplicate_id)), merged, unusable)


def _by_name(members: list[tuple[Rank, Mapping[str, Any]]], kind: str,
             only: Sequence[tuple[Rank, Mapping[str, Any]]] | None = None) -> list[Match]:
    """Records with the same name (same_name), each matched to the one that ranks first, for review.
    With `only`, just those records are matched, and only to records outside `only`."""
    by_name: dict[str, list[tuple[Rank, Mapping[str, Any]]]] = defaultdict(list)
    for m in members:
        by_name[split_name(m[1].get("name"))[0]].append(m)
    picked = {id(m[1]) for m in only} if only is not None else None
    out = []
    for same in by_name.values():
        same.sort(key=lambda m: (m[0], m[1]["account_id"]))
        anchors = [m[1] for m in same if picked is None or id(m[1]) not in picked]
        for _, dup in same:
            if (picked is not None and id(dup) not in picked) or not anchors or dup is anchors[0]:
                continue
            survivor = next((a for a in anchors if same_name(dup.get("name"), a.get("name"))), None)
            if survivor is not None and survivor is not dup:
                out.append(Match(dup["account_id"], survivor["account_id"], kind, "needs_review"))
    return out


def _near(members: list[tuple[Rank, Mapping[str, Any]]], taken: set[str]) -> list[Match]:
    """Records whose names are a slip of the keys apart and whose domains differ only in their ending (`brchlabs.com`
    and `brchlabs.net`). Either alone is common between strangers, so both are needed."""
    by_label: dict[str, list[tuple[Rank, Mapping[str, Any]]]] = defaultdict(list)
    for m in members:
        if m[1]["account_id"] not in taken:
            by_label[str(base_domain(m[1]["domain"])).split(".")[0]].append(m)
    out = []
    for same in by_label.values():
        same.sort(key=lambda m: (m[0], m[1]["account_id"]))
        kept: list[Mapping[str, Any]] = []
        for _, row in same:
            twin = next((k for k in kept if typo(row.get("name"), k.get("name"))), None)
            if twin is None:
                kept.append(row)
            else:
                out.append(Match(row["account_id"], twin["account_id"], "near_name", "needs_review"))
    return out


def typo(a: object, b: object) -> bool:
    """Two different names one or two letters apart (one, when they are short)."""
    x, y = (split_name(v or "")[0].replace(" ", "") for v in (a, b))
    room = 2 if min(len(x), len(y)) >= 8 else 1
    if x == y or min(len(x), len(y)) < 4 or abs(len(x) - len(y)) > room:
        return False
    row = list(range(len(y) + 1))
    for i, c in enumerate(x, 1):
        last, row[0] = row[0], i
        for j, d in enumerate(y, 1):
            last, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, last + (c != d))
    return row[-1] <= room


def score(result: Result, answer_key: Sequence[str]) -> dq.CheckResult:
    """Exact comparison with the answer key: anything missing or extra fails."""
    found, planted = {m.key() for m in result.matches}, set(answer_key)
    missing, extra = len(planted - found), len(found - planted)
    return dq.CheckResult("duplicates", missing + extra == 0, missing + extra, 0,
                          f"found {len(found)}, planted {len(planted)}, {missing} missing, {extra} extra")  # fmt: skip


def duplicate_rates(result: Result, live: int, *, max_rate: float) -> tuple[dq.CheckResult, dq.CheckResult]:
    """The duplicate rate now, and projected for when the safe merges are approved: each removes one live account."""
    safe = sum(m.action == "safe" for m in result.matches)
    out = []
    for name, dupes, accounts, tail in (
        ("duplicate_rate", len(result.matches), live, ""),
        ("duplicate_rate:if_safe_merges_applied", len(result.matches) - safe, live - safe,
         f" if the {safe} safe merges are approved (projected)"),
    ):
        if accounts <= 0:
            out.append(dq.CheckResult(name, False, 1.0, max_rate, "no live accounts"))
            continue
        rate = dupes / accounts
        out.append(dq.CheckResult(name, rate <= max_rate, rate, max_rate,
                                  f"{dupes} duplicates in {accounts} live accounts{tail}"))  # fmt: skip
    return out[0], out[1]


class MockCRM:
    """Stands in for a CRM behind the one call a real one would get."""

    # shortcut: the same shape as outbound's MockCRM and sync, copied; share one CRM client once reliability adds
    # typed clients (with retry and a dead-letter queue, which this call does not have yet).
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def merge_accounts(self, action: guard.Action, body: Mapping[str, Any]) -> bool:
        self.records.append(dict(body))
        return True


def sync(result: Result, merge: Callable[[guard.Action, Mapping[str, Any]], bool]) -> dict[str, str]:
    """One guarded write per safe match, ids only. Each outcome is `written`, `refused` (by the guard) or `failed`
    (the CRM said no). Any other error stops the run, so a broken CRM is never reported as a refusal."""
    outcome = {}
    for m in result.matches:
        if m.action != "safe":
            continue
        action = guard.Action("crm", "merge_accounts", "POST",
                              f"https://crm.test/v1/accounts/{quote(m.survivor_id, safe='')}/merges",
                              ("duplicate_id", "survivor_id", "kind"))  # fmt: skip
        try:
            wrote = merge(action, {"duplicate_id": m.duplicate_id, "survivor_id": m.survivor_id, "kind": m.kind})
            outcome[m.duplicate_id] = "written" if wrote else "failed"  # the CRM said no
        except guard.GuardRefused:
            outcome[m.duplicate_id] = "refused"
    return outcome


def merge_plan(result: Result, crm: Mapping[str, str]) -> dict[str, Any]:
    """Only ids, kinds, actions and CRM outcomes: no names, domains or contact data. `applied` is always False
    here, because nothing in this build changes the warehouse."""
    matches = [{**asdict(m), "crm": crm.get(m.duplicate_id, "not_sent")} for m in result.matches]
    counts = {k: sum(x["crm"] == k for x in matches) for k in ("written", "refused", "failed", "not_sent")}
    return {"matches": matches, "kinds": KINDS, "already_merged": result.already_merged,
            "unusable": result.unusable, "crm_sync": counts, "applied": False}  # fmt: skip
