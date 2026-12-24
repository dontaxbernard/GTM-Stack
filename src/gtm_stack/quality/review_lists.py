"""The records behind the scorecard, as two lists a person works through: `proposed_merges.csv` (which companies look
like one, which record to keep, and an empty `decision` column) and `records_to_fix.csv` (what each record is missing,
and what in it is probably wrong: `quality.plausible`).

Nothing here changes the CRM or the warehouse. The lists hold company names and domains, so they stay beside the
warehouse in the git-ignored out folder; people appear only as a contact's record id.
"""

from __future__ import annotations

import csv
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from gtm_stack.quality import dedupe, plausible

Rows = Sequence[Mapping[str, Any]]
MERGES, FIXES = "proposed_merges.csv", "records_to_fix.csv"
MERGE_HEADER = ("decision", "suggestion", "keep_record_id", "keep_name", "keep_domain", "keep_contacts", "keep_deals",
                "merge_record_id", "merge_name", "merge_domain", "merge_contacts", "merge_deals", "why")  # fmt: skip
FIX_HEADER = ("record", "record_id", "name", "contacts", "deals", "problem")
# Warehouse columns by the name a CRM user knows them by.
LABELS = {"domain": "website domain", "name": "name", "segment_id": "industry", "region": "country",
          "employees": "number of employees", "owner_id": "owner"}  # fmt: skip
WHY = {
    "spelling": "same name and same domain",
    "domain_alias": "same name; the domains differ only by a subdomain",
    "subsidiary": "one domain, but the names or legal forms differ or one is missing: may be separate companies",
    "cross_domain": "same name on different domains: may be two separate companies",
    "near_name": "nearly the same name, and websites that differ only in their ending: may be a typing mistake",
    "no_domain": "same name; one record has no usable domain",
}


def tidy(name: object) -> bool:
    """Not shouted or whispered: a CRM keeps the kept record's own spelling, so between equals the tidier one stays."""
    return isinstance(name, str) and not name.isupper() and not name.islower()


def links(accounts: Rows, contacts: Rows,
          deals: Rows) -> tuple[Counter[str], Counter[str], dict[str, tuple[int, ...]]]:  # fmt: skip
    """Contacts per account, deals per account, and each account's weight for `dedupe.find_duplicates`: its linked
    contacts and deals, then its filled fields, then a tidy name. The heavier record is the one to keep, so a
    merge moves less."""
    # shortcut: a busier or fuller record is kept even when it is the untidy one, and its spelling with it; propose the
    # other's name as a correction once a customer asks for names to be cleaned.
    people, money = Counter(str(c["account_id"]) for c in contacts), Counter(str(d["account_id"]) for d in deals)
    weight: dict[str, tuple[int, ...]] = {}
    for a in accounts:
        key = str(a["account_id"])
        weight[key] = people[key] + money[key], sum(a.get(f) not in (None, "") for f in LABELS), tidy(a.get("name"))
    return people, money, weight


def duplicates(accounts: Rows, contacts: Rows, deals: Rows) -> dedupe.Result:
    """Duplicate accounts, keeping the record with the most linked contacts and deals."""
    return dedupe.find_duplicates(accounts, links(accounts, contacts, deals)[2])


def merge_rows(accounts: Rows, contacts: Rows, deals: Rows, found: dedupe.Result) -> list[tuple[object, ...]]:
    """One row per proposed merge under MERGE_HEADER, the ones that look safe first, with no decision yet."""
    people, money, _ = links(accounts, contacts, deals)
    by_id = {str(a["account_id"]): a for a in accounts}

    def side(key: str) -> tuple[object, ...]:
        return key, by_id[key]["name"], by_id[key]["domain"], people[key], money[key]

    return [("", "merge" if m.action == "safe" else "check first", *side(m.survivor_id), *side(m.duplicate_id),
             WHY[m.kind]) for m in sorted(found.matches, key=lambda m: (m.action != "safe", m.survivor_id,
                                                                       m.duplicate_id))]  # fmt: skip


def write(out: Path, accounts: Rows, contacts: Rows, deals: Rows, found: dedupe.Result, *, now: datetime,
          mail: Mapping[str, str] | None = None, clash: Collection[str] = ()) -> dict[str, int]:  # fmt: skip
    """Write both lists into `out` and return how many merges look safe, how many need a check, and how many records
    have something to fix."""
    people, money, _ = links(accounts, contacts, deals)
    merges = merge_rows(accounts, contacts, deals, found)
    fixes: list[tuple[object, ...]] = []
    # Companies with the most deals, then contacts, first: those gaps cost the most.
    for a in sorted(accounts, key=lambda a: (-money[a["account_id"]], -people[a["account_id"]])):
        missing = [label for f, label in LABELS.items() if a.get(f) in (None, "")]
        if why := ["missing: " + ", ".join(missing)] * bool(missing) + plausible.account(a):
            key = a["account_id"]
            fixes.append(("company", key, a["name"], people[key], money[key], "; ".join(why)))
    for record, wrong in (("contact", plausible.contacts(contacts, accounts, mail or {})),
                          ("deal", plausible.deals(deals, accounts, now, clash))):  # fmt: skip
        fixes += [(record, key, "", "", "", "; ".join(why)) for key, why in wrong.items()]
    save(out / MERGES, MERGE_HEADER, merges)
    save(out / FIXES, FIX_HEADER, fixes)
    safe = sum(m.action == "safe" for m in found.matches)
    return {"merge": safe, "check": len(found.matches) - safe, "fix": len(fixes)}


def _cell(value: object) -> object:
    """CRM text is untrusted: a cell a spreadsheet would run as a formula gets a leading quote, so it stays text."""
    return "'" + value if isinstance(value, str) and value.lstrip()[:1] in ("=", "+", "-", "@") else value


def save(path: Path, header: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
    """One list as a CSV file a spreadsheet opens safely."""
    with path.open("w", encoding="utf-8-sig", newline="") as f:  # the byte-order mark makes Excel read UTF-8
        out = csv.writer(f)
        out.writerow(header)
        out.writerows([_cell(v) for v in row] for row in rows)
