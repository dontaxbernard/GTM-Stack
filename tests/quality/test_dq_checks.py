import json
from datetime import UTC, datetime, timedelta
from typing import Any

from gtm_stack.quality import checks as dq

NOW = datetime(2026, 11, 29, tzinfo=UTC)


def test_row_count_bounds() -> None:
    assert dq.row_count([{}] * 3, min=1).passed
    assert not dq.row_count([], min=1).passed
    assert not dq.row_count([{}] * 3, min=1, max=2).passed
    assert dq.row_count([{}] * 2, min=1, max=2).passed


def test_null_rate_counts_none_and_empty_and_fails_on_no_rows() -> None:
    r = dq.null_rate([{"a": None}, {"a": ""}, {"a": "x"}, {}], "a", max_rate=0.5)
    assert r.observed == 0.75 and not r.passed
    assert dq.null_rate([{"a": "x"}], "a", max_rate=0.0).passed
    assert not dq.null_rate([], "a", max_rate=1.0).passed


def test_referential_finds_orphans_and_ignores_null_keys() -> None:
    parent = [{"id": 1}]
    r = dq.referential([{"p": 1}, {"p": 2}, {"p": None}], parent, fk="p", pk="id")
    assert r.observed == 1 and not r.passed
    assert dq.referential([{"p": 1}], parent, fk="p", pk="id").passed


def test_freshness_newest_row_mode() -> None:
    rows = [{"t": "2026-11-28T00:00:00Z"}, {"t": "2025-01-01T00:00:00Z"}]
    assert dq.freshness(rows, "t", max_age=timedelta(days=2), now=NOW).passed
    assert not dq.freshness(rows[1:], "t", max_age=timedelta(days=2), now=NOW).passed
    # A bare date is read as UTC midnight.
    assert dq.freshness([{"t": "2026-11-01"}], "t", max_age=timedelta(days=45), now=NOW).passed


def test_freshness_every_row_mode_counts_each_stale_row() -> None:
    rows = [{"t": "2026-11-28T00:00:00Z"}, {"t": "2025-01-01T00:00:00Z"}]
    r = dq.freshness(rows, "t", max_age=timedelta(days=2), now=NOW, every_row=True)
    assert r.observed == 1 and not r.passed
    assert dq.freshness(rows[:1], "t", max_age=timedelta(days=2), now=NOW, every_row=True).passed


def test_freshness_fails_closed_on_bad_or_missing_timestamps() -> None:
    day = timedelta(days=2)
    assert not dq.freshness([], "t", max_age=day, now=NOW).passed
    assert not dq.freshness([{"t": "garbage"}], "t", max_age=day, now=NOW).passed
    # A timezone-less timestamp is ambiguous, so it never counts as fresh.
    assert not dq.freshness([{"t": "2026-11-28T00:00:00"}], "t", max_age=day, now=NOW).passed
    mixed: list[dict[str, Any]] = [{"t": "2026-11-28T00:00:00Z"}, {"t": None}]
    assert not dq.freshness(mixed, "t", max_age=day, now=NOW).passed
    assert dq.freshness(mixed, "t", max_age=day, now=NOW, every_row=True).observed == 1


def test_schema_rules() -> None:
    schema: dq.Schema = {"a": int, "b": (str, type(None))}
    assert dq.matches_schema({"a": 1, "b": None}, schema)
    assert not dq.matches_schema({"a": 1}, schema)  # missing column
    assert not dq.matches_schema({"a": 1, "b": "x", "c": 2}, schema)  # invented column
    assert not dq.matches_schema({"a": "1", "b": "x"}, schema)  # wrong type
    assert not dq.matches_schema({"a": True, "b": "x"}, schema)  # bool is not a number here
    assert dq.matches_schema({"a": True}, {"a": bool})
    assert dq.matches_schema({"a": False}, {"a": (bool, int)})
    assert dq.schema_valid_rate([{"a": 1, "b": None}, {"a": "x", "b": None}], schema, min_rate=0.5).passed
    assert not dq.schema_valid_rate([], schema, min_rate=0.0).passed


def test_suite_report_outputs_and_empty_suite_fails() -> None:
    ok = dq.row_count([{}], min=1)
    bad = dq.row_count([], min=1)
    good = dq.run_suite("s", [ok])
    assert good.passed and json.loads(good.to_json())["passed"] is True
    report = dq.run_suite("<s>", [ok, bad])
    assert not report.passed
    page = report.to_html()
    assert "Checks failed" in page and "&lt;s&gt;" in page and "FAIL" in page
    assert "All checks passed" in good.to_html()
    assert not dq.run_suite("empty", []).passed


def test_completeness_counts_rows_with_every_field_filled() -> None:
    rows: list[dict[str, Any]] = [{"a": 1, "b": "x"}, {"a": 0, "b": "y"}, {"a": None, "b": "z"}, {"a": 2, "b": ""}]
    r = dq.completeness(rows, ("a", "b"), min_rate=0.5)
    assert (r.name, r.passed, r.observed, r.threshold) == ("completeness", True, 0.5, 0.5)  # 0 is filled
    assert r.detail == "2 of 4 rows have all 2 fields"
    assert not dq.completeness(rows, ("a", "b"), min_rate=0.51).passed
    assert dq.completeness([{"a": " "}], ("a",), min_rate=1.0).passed  # same empty rule as null_rate
    assert dq.completeness([{"a": 1}], ("a", "missing"), min_rate=0.1).observed == 0.0
    none = dq.completeness([], ("a",), min_rate=0.0)
    assert (none.passed, none.observed, none.detail) == (False, 0.0, "no rows to check")
    cols = dq.completeness([{"a": 1}], (), min_rate=0.0)
    assert (cols.passed, cols.observed, cols.detail) == (False, 0.0, "no columns to check")


def test_suite_markdown_escapes_cells_and_keeps_the_verdict() -> None:
    bad = dq.CheckResult("odd|name", False, 0.5, 1, "a|b\\c\nd\re")
    md = dq.run_suite("Suite | x", [bad, dq.row_count([{}], min=1)]).to_markdown()
    lines = md.splitlines()
    assert lines[:3] == ["## Suite \\| x", "", "Checks failed"]
    assert lines[4:6] == ["| Check | Result | Observed | Threshold | Detail |", "| --- | --- | --- | --- | --- |"]
    assert lines[6] == "| odd\\|name | FAIL | 0.5 | 1 | a\\|b\\\\c d e |"
    assert lines[7] == "| row_count | pass | 1 | 1 | 1 rows, expected 1 to any |" and len(lines) == 8
    assert "All checks passed" in dq.run_suite("s", [dq.row_count([{}], min=1)]).to_markdown()
    empty = dq.run_suite("e", []).to_markdown().splitlines()
    assert empty[2] == "Checks failed" and empty[-1] == "| --- | --- | --- | --- | --- |"
