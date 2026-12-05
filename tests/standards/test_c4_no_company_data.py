"""Criterion 4: no company data in the repo, its fixtures or its run records."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import standards as s
from std_helpers import edit, write

from gtm_stack import crm
from gtm_stack.cli import run_health
from gtm_stack.core.client import Monitor

ROOT = Path(__file__).resolve().parents[2]
# Built in pieces, so this file itself holds no real-looking address or number.
REAL = "owner@" + "realbusiness.com"
PHONE = "(415) " + "555-2671"


def test_the_repo_meets_criterion_4() -> None:
    assert s.check_emails(ROOT) == []
    assert s.check_phones(ROOT) == []
    assert s.check_fixtures(ROOT) == []
    assert s.check_gitleaks_subset(ROOT) == []


def test_the_held_out_key_records_where_it_came_from() -> None:
    key = json.loads((ROOT / "fixtures/quality/dedupe-heldout-v1.json").read_text(encoding="utf-8"))
    assert key["synthetic"] is True and "remain in git history" in key["provenance"]


@pytest.mark.planted(criterion=4)
def test_planted_real_looking_contacts(copy: Path) -> None:
    write(copy, "docs/contacts.md", f"Write to {REAL} or call {PHONE}. Test: a@b.test, "
          "c@example.com, d@sub.example.org, e@x.invalid, ok (212) 555-0123.\n")  # fmt: skip
    write(copy, "docs/free.md", "kesselbakery@gmail.com\n")
    write(copy, "tests/core/test_free.py", "ADDR = 'w@gmail.com'\n")
    assert s.check_emails(copy) == [
        f"docs/contacts.md: {REAL} is not at a reserved domain (example.com, .test, .example, .invalid)",
        "docs/free.md: kesselbakery@gmail.com is not at a reserved domain (example.com, .test, .example, .invalid)"]
    assert s.check_phones(copy) == [f"docs/contacts.md: {PHONE} is not in the fictional 555-01xx range"]


@pytest.mark.planted(criterion=4)
def test_planted_fixture_without_provenance(copy: Path) -> None:
    write(copy, "fixtures/crm/export.json", '{"accounts": []}\n')
    write(copy, "fixtures/crm/notes.json", "not json\n")
    write(copy, "fixtures/crm/listed.json", '["synthetic", true]\n')
    edit(copy, "tests/standards/allowlist.toml", 'script = "scripts/make_engine_fixtures.py"',
         'script = "scripts/make_gone.py"')  # fmt: skip
    assert s.check_fixtures(copy) == [
        "allowlist.toml: generator scripts/make_gone.py is missing",
        "allowlist.toml: tests/repo/test_engine_tools.py must regenerate with scripts/make_gone.py",
        'fixtures/crm/export.json: a hand-written fixture carries "synthetic": true and a "provenance" line',
        'fixtures/crm/listed.json: a hand-written fixture carries "synthetic": true and a "provenance" line',
        'fixtures/crm/notes.json: a hand-written fixture carries "synthetic": true and a "provenance" line']


@pytest.mark.planted(criterion=4)
def test_planted_wider_gitleaks_allowlist(copy: Path) -> None:
    write(copy, ".gitleaks.toml", '[allowlist]\npaths = ["tests/inbound/test_inbound.py", "fixtures/"]\n'
          'regexes = ["noreply@anthropic\\\\.com", ".*"]\nstopwords = ["x"]\n\n'
          '[[allowlists]]\nregexes = ["x@other' '.com.pl"]\n')  # fmt: skip
    assert s.check_gitleaks_subset(copy) == [
        ".gitleaks.toml: path 'fixtures/' is not in allowlist.toml",
        ".gitleaks.toml: regex '.*' is not in allowlist.toml",
        ".gitleaks.toml: allowlist key 'stopwords' widens it beyond allowlist.toml"]


@pytest.mark.planted(criterion=4)
@pytest.mark.parametrize(("job", "detail"), [("crm-import-hubspot", "Kessel Bakery"),
                                             ("crm-import-hubspot", "import failed: " + REAL),
                                             ("Kessel Bakery", ""), ("crm-import-hubspot", "1 of 2 checks; token=abc")])
def test_planted_company_text_in_a_health_record(tmp_path: Path, job: str, detail: str) -> None:
    with pytest.raises(ValueError, match="run health: "):
        run_health.record(tmp_path, job, ok=False, monitor=Monitor(), detail=detail)
    assert not (tmp_path / "health").exists()


def test_health_records_keep_only_codes_and_counts(tmp_path: Path) -> None:
    for detail in ("", "3 of 5 data-quality checks meet target", "import failed: no_token", "unexpected KeyError"):
        assert run_health.record(tmp_path, "crm-import-salesforce", ok=True, monitor=Monitor(), detail=detail)
    assert len((tmp_path / "health/runs.jsonl").read_text(encoding="utf-8").splitlines()) == 4


def test_an_import_failure_kind_is_from_the_closed_list() -> None:
    assert crm.ImportFailed("no_token", "hubspot: no token given").kind == "no_token"
    with pytest.raises(ValueError, match="unknown import failure kind"):
        crm.ImportFailed("Kessel Bakery", "x")
