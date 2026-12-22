"""Shared data-quality checks. Each returns a `CheckResult`; nothing raises or passes silently.

`run_suite` turns a list of results into one report. The caller (or CLI) must act on `report.passed`.
"""

from __future__ import annotations

import html
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

Row = Mapping[str, Any]
# A schema is {column: allowed type or tuple of types}. Every column is required; use type(None) to allow null.
Schema = Mapping[str, type | tuple[type, ...]]


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    observed: float
    threshold: float
    detail: str


@dataclass(frozen=True)
class SuiteReport:
    name: str
    results: tuple[CheckResult, ...]

    @property
    def passed(self) -> bool:
        # An empty suite proves nothing, so it fails.
        return bool(self.results) and all(r.passed for r in self.results)

    def to_json(self) -> str:
        return json.dumps({"suite": self.name, "passed": self.passed, "results": [asdict(r) for r in self.results]},
                          indent=2)  # fmt: skip

    def to_markdown(self) -> str:
        def cell(value: object) -> str:
            return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\r", " ").replace("\n", " ")

        rows = "".join(
            f"| {cell(r.name)} | {'pass' if r.passed else 'FAIL'} | {r.observed:g} | {r.threshold:g} "
            f"| {cell(r.detail)} |\n"
            for r in self.results
        )
        verdict = "All checks passed" if self.passed else "Checks failed"
        return (f"## {cell(self.name)}\n\n{verdict}\n\n| Check | Result | Observed | Threshold | Detail |\n"
                f"| --- | --- | --- | --- | --- |\n{rows}")  # fmt: skip

    def to_html(self) -> str:
        body = "".join(
            f"<tr class={'ok' if r.passed else 'bad'}><td>{html.escape(r.name)}</td>"
            f"<td>{'pass' if r.passed else 'FAIL'}</td><td>{r.observed:g}</td><td>{r.threshold:g}</td>"
            f"<td>{html.escape(r.detail)}</td></tr>"
            for r in self.results
        )
        verdict = "All checks passed" if self.passed else "Checks failed"
        return (
            f"<!doctype html><meta charset=utf-8><title>{html.escape(self.name)}</title>"
            "<style>body{font:15px system-ui;margin:2rem;color:#222;background:#fff}"
            "table{border-collapse:collapse}td,th{padding:.4rem .8rem;border-bottom:1px solid #ddd;text-align:left}"
            ".bad td:nth-child(2){color:#b00020;font-weight:600}.ok td:nth-child(2){color:#1b6e2d}</style>"
            f"<h1>{html.escape(self.name)}</h1><p>{verdict}</p>"
            "<table><tr><th>Check</th><th>Result</th><th>Observed</th><th>Threshold</th><th>Detail</th></tr>"
            f"{body}</table>"
        )


def row_count(rows: Sequence[Row], *, min: int, max: int | None = None) -> CheckResult:
    n = len(rows)
    ok = n >= min and (max is None or n <= max)
    return CheckResult("row_count", ok, n, min, f"{n} rows, expected {min} to {'any' if max is None else max}")


def null_rate(rows: Sequence[Row], column: str, *, max_rate: float) -> CheckResult:
    if not rows:
        return CheckResult(f"null_rate:{column}", False, 1.0, max_rate, "no rows to check")
    nulls = sum(1 for r in rows if r.get(column) in (None, ""))
    rate = nulls / len(rows)
    return CheckResult(f"null_rate:{column}", rate <= max_rate, rate, max_rate, f"{nulls} of {len(rows)} empty")


def completeness(rows: Sequence[Row], columns: Sequence[str], *, min_rate: float) -> CheckResult:
    """Share of rows with every column filled. Empty means None or "", as in `null_rate`, so 0 is filled."""
    if not rows or not columns:
        return CheckResult("completeness", False, 0.0, min_rate, f"no {'rows' if not rows else 'columns'} to check")
    full = sum(1 for r in rows if all(r.get(c) not in (None, "") for c in columns))
    rate = full / len(rows)
    return CheckResult("completeness", rate >= min_rate, rate, min_rate,
                       f"{full} of {len(rows)} rows have all {len(columns)} fields")  # fmt: skip


def referential(child: Sequence[Row], parent: Sequence[Row], *, fk: str, pk: str, name: str = "") -> CheckResult:
    """`name` tells two tables with the same key apart on one scorecard."""
    keys = {r[pk] for r in parent}
    orphans = [r for r in child if r.get(fk) is not None and r.get(fk) not in keys]
    return CheckResult(name or f"referential:{fk}->{pk}", not orphans, len(orphans), 0,
                       f"{len(orphans)} of {len(child)} rows point at a missing {pk}")  # fmt: skip


def _parse(value: Any) -> datetime | None:
    """ISO-8601 with a timezone, or a bare date (taken as UTC midnight). Anything else is unreadable."""
    text = str(value)
    try:
        ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts.replace(tzinfo=UTC) if len(text) == 10 else ts


def freshness(
    rows: Sequence[Row], column: str, *, max_age: timedelta, now: datetime, every_row: bool = False
) -> CheckResult:
    """The newest row must be newer than `max_age` (is the feed still arriving?). With `every_row`, each row
    must be (is any record stale?). Unreadable or timezone-less timestamps always count as stale."""
    name = f"freshness:{column}"
    days = max_age.total_seconds() / 86400
    stamps = [_parse(r.get(column)) for r in rows]
    good = [t for t in stamps if t is not None and t.tzinfo is not None]
    if not good:
        return CheckResult(name, False, len(rows), days, "no readable timestamps: the feed may have stopped")
    stale = len(rows) - len(good) + sum(now - t > max_age for t in good)
    age = (now - max(good)).total_seconds() / 86400
    if every_row:
        return CheckResult(name, stale == 0, stale, days, f"{stale} of {len(rows)} rows older than {days:g} days")
    return CheckResult(name, age <= days and len(good) == len(rows), age, days,
                       f"newest row is {age:.1f} days old; {len(rows) - len(good)} unreadable")


def matches_schema(row: Row, schema: Schema) -> bool:
    if set(row) - set(schema):
        return False  # unexpected columns are invented data
    for col, typ in schema.items():
        if col not in row:
            return False
        val = row[col]
        # bool is an int in Python; never accept it for a numeric column.
        if isinstance(val, bool) and not (typ is bool or (isinstance(typ, tuple) and bool in typ)):
            return False
        if not isinstance(val, typ):
            return False
    return True


def schema_valid_rate(rows: Sequence[Row], schema: Schema, *, min_rate: float) -> CheckResult:
    if not rows:
        return CheckResult("schema_valid_rate", False, 0.0, min_rate, "no rows to check")
    valid = sum(matches_schema(r, schema) for r in rows)
    rate = valid / len(rows)
    return CheckResult("schema_valid_rate", rate >= min_rate, rate, min_rate, f"{valid} of {len(rows)} rows valid")


def run_suite(name: str, checks: Sequence[CheckResult]) -> SuiteReport:
    return SuiteReport(name, tuple(checks))
