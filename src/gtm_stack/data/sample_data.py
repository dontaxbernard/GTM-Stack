"""One seeded generator for the shared 9-table account model.

Same seed, same numbers, on any machine. Every company, person and domain is made up (`.test` domains).
Contact emails are never stored, only their SHA-256. With `plants=True` (the default) it also plants known
data-quality problems and returns an answer key, so checks can be tested against a known answer; with
`plants=False` the data is clean and every check should pass.
"""

from __future__ import annotations

import csv
import hashlib
import json
import random
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

SEED = 20261129
# The day the sample data is "as of", so freshness checks give the same answer forever.
AS_OF = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
VERTICALS = ("fintech", "healthcare", "logistics", "devtools", "retail")
REGIONS = ("na", "emea", "apac")
ROLES = ("VP Engineering", "Head of Sales", "RevOps Lead", "CFO", "Head of Growth")
SENIORITY = ("vp", "director", "manager")
SIGNAL_KINDS = ("funding", "hiring", "usage", "onchain")
STAGES = ("discovery", "evaluation", "proposal", "closed")
PLANS = ("starter", "growth", "scale")
WORDS = ("alder", "birch", "cobalt", "drift", "elm", "fern", "granite", "harbor", "iris", "juniper",
         "kestrel", "lumen", "maple", "nimbus", "onyx", "pine", "quarry", "river", "slate", "tundra")  # fmt: skip
SUFFIXES = ("labs", "works", "freight", "health", "ledger", "supply", "systems", "cloud")
OWNERS = tuple(f"rep-{i:02d}" for i in range(1, 13))
STALE_AFTER = timedelta(days=90)
TABLES = ("segments", "accounts", "contacts", "signals", "touches", "opportunities", "usage_daily", "billing")


def segment_id(vertical: str) -> str:
    """Same key format the engine link uses for an engine segment (`vertical=<name>`)."""
    return f"vertical={vertical}"


def email_hash(address: str) -> str:
    return hashlib.sha256(address.strip().lower().encode()).hexdigest()


@dataclass
class Dataset:
    tables: dict[str, list[dict[str, Any]]]
    answer_key: dict[str, list[str]] = field(default_factory=dict)


def _ts(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def generate(n_accounts: int = 2000, *, seed: int = SEED, plants: bool = True, usage_days: int = 365) -> Dataset:
    # Seeded on purpose so the sample data repeats; never used for secrets.
    rng = random.Random(seed)  # nosec B311
    key: dict[str, list[str]] = {k: [] for k in ("duplicate_accounts", "missing_owner", "stale_signals",
                                                  "orphan_contacts", "late_billing")}  # fmt: skip
    segments = [{"segment_id": segment_id(v), "name": v.title(), "rules": json.dumps({"vertical": v}), "version": 1}
                for v in VERTICALS]  # fmt: skip
    accounts: list[dict[str, Any]] = []
    for i in range(n_accounts):
        name = f"{WORDS[i % len(WORDS)].title()} {SUFFIXES[(i // len(WORDS)) % len(SUFFIXES)].title()} {i:04d}"
        aid = f"acc-{i:05d}"
        accounts.append({
            "account_id": aid, "domain": f"{name.lower().replace(' ', '-')}.test", "name": name,
            "segment_id": segment_id(rng.choice(VERTICALS)), "employees": rng.randint(10, 5000),
            "region": rng.choice(REGIONS), "owner_id": rng.choice(OWNERS),
            "source_ids": json.dumps({"crm": f"crm-{i:05d}", "product": f"prd-{i:05d}", "billing": f"bil-{i:05d}"}),
            "merged_into": None,
        })  # fmt: skip
    base = list(accounts)
    if plants:
        for j, orig in enumerate(rng.sample(base, max(1, n_accounts * 4 // 100))):
            kind = ("spelling", "domain_alias", "subsidiary")[j % 3]
            dup = dict(orig, account_id=f"acc-d{j:04d}", source_ids=json.dumps({"crm": f"crm-d{j:04d}"}))
            if kind == "spelling":
                dup["name"] = orig["name"].replace(" ", "  ", 1).upper()
            elif kind == "domain_alias":
                dup["domain"] = "www." + orig["domain"]
            else:
                dup["name"] = orig["name"] + " Holdings"
                dup["domain"] = "eu." + orig["domain"]
            accounts.append(dup)
            key["duplicate_accounts"].append(f"{dup['account_id']}>{orig['account_id']}:{kind}")
        # After the duplicates, so a duplicate never inherits a planted missing owner.
        for acc in rng.sample(base, max(1, n_accounts * 3 // 100)):
            acc["owner_id"] = None
            key["missing_owner"].append(acc["account_id"])

    contacts: list[dict[str, Any]] = []
    for acc in base:
        for k in range(3):
            first = WORDS[rng.randrange(len(WORDS))]
            contacts.append({
                "contact_id": f"con-{acc['account_id'][4:]}-{k}", "account_id": acc["account_id"],
                "role": rng.choice(ROLES), "seniority": rng.choice(SENIORITY),
                "email_hash": email_hash(f"{first}.{k}@{acc['domain']}"),
                # Verified within the last 60 days, so no sample list is stale (outbound.lists).
                "last_verified_at": _ts(AS_OF - timedelta(days=(len(contacts) * 7) % 60)),
            })  # fmt: skip
    touches: list[dict[str, Any]] = []
    for n, c in enumerate(contacts[::2]):
        touches.append({"touch_id": f"tch-{n:05d}", "account_id": c["account_id"], "contact_id": c["contact_id"],
                        "channel": "email", "campaign_id": "dec-20261104-question-subjects-k2p9",
                        "arm_id": "AB"[n % 2], "sequence_step": 1 + n % 3,
                        "at": _ts(AS_OF - timedelta(days=rng.randint(1, 25)))})  # fmt: skip
    if plants:
        for c in rng.sample(contacts, max(1, len(contacts) // 100)):
            c["account_id"] = "acc-gone-" + c["contact_id"][4:]
            key["orphan_contacts"].append(c["contact_id"])

    signals: list[dict[str, Any]] = []
    for n, acc in enumerate(base):
        seen = AS_OF - timedelta(days=rng.randint(0, 60), hours=rng.randint(0, 23))
        signals.append({"signal_id": f"sig-{n:05d}", "account_id": acc["account_id"],
                        "kind": rng.choice(SIGNAL_KINDS), "strength": round(rng.random(), 3),
                        "seen_at": _ts(seen), "source": "mock-signals"})  # fmt: skip
    if plants:
        for s in rng.sample(signals, max(1, len(signals) // 20)):
            s["seen_at"] = _ts(AS_OF - STALE_AFTER - timedelta(days=rng.randint(1, 200)))
            key["stale_signals"].append(s["signal_id"])

    customers = base[: max(1, n_accounts // 5)]
    opportunities: list[dict[str, Any]] = []
    for n, acc in enumerate(base[: n_accounts // 2]):
        created = AS_OF - timedelta(days=rng.randint(20, 300))
        won = acc in customers
        opportunities.append({
            "opp_id": f"opp-{n:05d}", "account_id": acc["account_id"],
            "stage": "closed" if won or n % 3 == 0 else rng.choice(STAGES[:3]),
            "amount": rng.randint(5, 120) * 1000, "created_at": _ts(created),
            "closed_at": _ts(created + timedelta(days=rng.randint(10, 19))) if won or n % 3 == 0 else None,
            "outcome": "won" if won else ("lost" if n % 3 == 0 else None),
            "loss_reason": None if won or n % 3 else rng.choice(("price", "timing", "no_decision")),
            "first_touch_id": f"tch-{n:05d}" if n < len(touches) else None,
        })  # fmt: skip

    usage_daily: list[dict[str, Any]] = []
    billing: list[dict[str, Any]] = []
    today = AS_OF.date()
    last_month = today.replace(day=1)
    months = [_add_months(last_month, -k) for k in range(12)]
    for acc in customers:
        size = max(1, acc["employees"] // 50)
        for d in range(usage_days):
            usage_daily.append({"account_id": acc["account_id"], "day": (today - timedelta(days=d + 1)).isoformat(),
                                "active_users": rng.randint(0, size), "key_events": rng.randint(0, size * 5)})
        plan = rng.choice(PLANS)
        for m in months:
            billing.append({"account_id": acc["account_id"], "month": m.isoformat(), "plan": plan,
                            "mrr": {"starter": 500, "growth": 2000, "scale": 8000}[plan], "status": "active"})
    if plants:
        # The billing feed is late: the latest month never arrived.
        billing = [b for b in billing if b["month"] != last_month.isoformat()]
        key["late_billing"].append(last_month.isoformat())

    tables = {"segments": segments, "accounts": accounts, "contacts": contacts, "signals": signals,
              "touches": touches, "opportunities": opportunities, "usage_daily": usage_daily, "billing": billing}
    return Dataset(tables, {k: sorted(v) for k, v in key.items()} if plants else {})


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return d.replace(year=d.year + y, month=m + 1)


def write_csv(ds: Dataset, out: Path) -> list[Path]:
    """One CSV per table (for the mock CRM import), plus the answer key as JSON."""
    out.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in TABLES:
        rows = ds.tables[name]
        path = out / f"{name}.csv"
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        paths.append(path)
    (out / "answer_key.json").write_text(json.dumps(ds.answer_key, indent=2) + "\n", encoding="utf-8")
    return paths


def sql_literal(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int | float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def write_sql(ds: Dataset, path: Path) -> Path:
    """Plain INSERT statements that run on both SQLite and Postgres."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for name in TABLES:
            for row in ds.tables[name]:
                cols = ", ".join(row)
                vals = ", ".join(sql_literal(v) for v in row.values())
                # Table names are our fixed TABLES; column names are trusted keys of our generated rows (not checked);
                # every value goes through sql_literal.
                fh.write(f"INSERT INTO {name} ({cols}) VALUES ({vals});\n")  # nosec B608
    return path
