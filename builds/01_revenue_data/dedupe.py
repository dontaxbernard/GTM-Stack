"""Build 1: find duplicate accounts and propose merges. Nothing is written without a person's yes.

Accounts are grouped by base domain. In each group the record with the most source systems survives, and
every other record is a duplicate of it. A duplicate whose name differs from the survivor's is flagged for
review, because a company sharing a domain may be a separate customer.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote

import dq_checks as dq
import gtm_guard as guard

POLICY = guard.Policy(reads={}, writes={"crm": frozenset({"merge_accounts"})})

# What each kind means, written into the merge plan for the person reading it. The names follow the answer key.
KINDS = {
    "spelling": "same name after case and spacing, same domain: safe to merge once approved",
    "domain_alias": "same name, domain differs only below the base domain: safe to merge once approved",
    "subsidiary": "different name on the same base domain: may be a separate company, so it needs review",
}


@dataclass(frozen=True)
class Match:
    duplicate_id: str
    survivor_id: str
    kind: str  # "spelling" | "domain_alias" | "subsidiary"
    action: str  # "safe" | "needs_review"

    def key(self) -> str:
        """Same format as the sample data's answer key."""
        return f"{self.duplicate_id}>{self.survivor_id}:{self.kind}"


@dataclass(frozen=True)
class Result:
    matches: tuple[Match, ...]
    already_merged: int
    unusable: int


def _host(domain: object) -> str | None:
    if not isinstance(domain, str):
        return None
    host = domain.strip().lower().rstrip(".")
    return host if "." in host else None


# shortcut: the common two-label public suffixes only, not the full Public Suffix List (not in the standard
# library); add a suffix here when a real CRM shows one, or vendor the list if many appear.
TWO_LABEL_SUFFIXES = frozenset([
    "ac.uk", "co.uk", "gov.uk", "org.uk", "ltd.uk", "plc.uk", "com.au", "net.au", "org.au", "co.nz", "co.jp",
    "co.kr", "co.in", "co.il", "co.za", "com.br", "com.mx", "com.ar", "com.sg", "com.hk", "com.cn", "com.tr",
    "com.tw",
])  # fmt: skip
# Domains many unrelated accounts share (webmail): grouping on them would merge strangers, so they never group.
SHARED_DOMAINS = frozenset([
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
    "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.de", "yandex.ru",
    "mail.ru", "qq.com", "163.com",
])  # fmt: skip


def base_domain(domain: object) -> str | None:
    """The registrable domain (`eu.acme.co.uk` -> `acme.co.uk`), or None for an empty, non-text or dotless domain
    or a shared webmail domain."""
    host = _host(domain)
    if host is None:
        return None
    labels = host.split(".")
    n = 3 if ".".join(labels[-2:]) in TWO_LABEL_SUFFIXES and len(labels) > 2 else 2
    base = ".".join(labels[-n:])
    return None if base in SHARED_DOMAINS else base


def _sources(value: object) -> int | None:
    try:
        parsed = json.loads(value) if isinstance(value, str) else None
    except json.JSONDecodeError:
        return None
    return len(parsed) if isinstance(parsed, dict) else None


def _name(value: object) -> str:
    return " ".join(str(value).casefold().split())


def find_duplicates(accounts: Sequence[Mapping[str, Any]]) -> Result:
    # shortcut: the base domain is the only identity, so one company on two domains is never found, and parent and
    # child accounts on one domain are matched (as `subsidiary`, needs review); add name and source-id matching next.
    groups: dict[str, list[tuple[int, Mapping[str, Any]]]] = defaultdict(list)
    merged = unusable = 0
    for row in accounts:
        if row.get("merged_into"):
            merged += 1
            continue
        key, sources = base_domain(row.get("domain")), _sources(row.get("source_ids"))
        if key is None or sources is None:
            unusable += 1
            continue
        groups[key].append((sources, row))
    matches = []
    for members in groups.values():
        # shortcut: "most source systems wins" stands in for "best record", and ties use plain string order
        # (acc-10 before acc-2); use record completeness and recency once real feeds carry them.
        members.sort(key=lambda m: (-m[0], m[1]["account_id"]))
        survivor = members[0][1]
        for _, dup in members[1:]:
            # shortcut: names only match through case and spacing, so a real typo is reported as `subsidiary`
            # (needs review, never safe); add an edit-distance check if reviewers see too many.
            same_name = _name(dup.get("name")) == _name(survivor.get("name"))
            if not same_name:
                kind = "subsidiary"
            elif _host(dup["domain"]) == _host(survivor["domain"]):
                kind = "spelling"
            else:
                kind = "domain_alias"
            matches.append(Match(dup["account_id"], survivor["account_id"], kind,
                                 "safe" if same_name else "needs_review"))  # fmt: skip
    return Result(tuple(sorted(matches, key=lambda m: m.duplicate_id)), merged, unusable)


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

    # shortcut: the same shape as Build 2's MockCRM and sync, copied; share one CRM client once Build 3 adds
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
