"""Criterion 3: every write is declared where the detector can see it, listed in writes.toml, and needs a yes."""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest
import standards as s
from std_helpers import edit, write

from gtm_stack import core as g

ROOT = Path(__file__).resolve().parents[2]
with (ROOT / "tests/standards/writes.toml").open("rb") as f:
    LISTED = tomllib.load(f)


def test_the_repo_meets_criterion_3() -> None:
    assert s.check_declarations(ROOT) == []
    assert len(LISTED["writes"]) == 13 and len(LISTED["post_reads"]) == 14


def found(repo: Path) -> list[str]:
    return [v.split(": ", 1)[1] for v in s.check_declarations(repo)]


@pytest.mark.planted(criterion=3)
def test_planted_unlisted_write(copy: Path) -> None:
    write(copy, "src/gtm_stack/crm/cleanup.py", "from gtm_stack import core as g\n\n"
          'P = g.Policy(reads={}, writes={"crm": frozenset({"delete_contact"})})\n')  # fmt: skip
    assert found(copy) == ["writes crm.delete_contact is declared in code but not listed"]


@pytest.mark.planted(criterion=3)
def test_planted_unlisted_provider_write_and_post_read(copy: Path) -> None:
    write(copy, "src/gtm_stack/enrichment/extra.py", "from gtm_stack import connections as ig\n\n"
          'P = ig.Provider("acme_api", "enrichment", "A", "https://a.test", (), reads={"q": "/q"}, test=None,\n'
          '                headers=None, writes={"push": "/p"}, post_reads=frozenset({"q"}))\n')  # fmt: skip
    assert found(copy) == ["writes acme_api.push is declared in code but not listed",
                           "post_reads acme_api.q is declared in code but not listed"]


HIDDEN = {
    "P = g.Policy(reads={}, writes=WRITES)\n": "Policy writes must be a literal dict of literal sets",
    'P = g.Policy(reads={}, writes={"crm": OPS})\n': "Policy writes['crm'] must be a literal set",
    "P = g.Policy(**KW)\n": "** or * unpacking hides what Policy declares",
    'P = g.Policy({}, {"crm": frozenset({"x"})})\n': "pass ['writes'] to Policy by keyword",
    "P = make(writes={})\n": "writes/post_reads passed to make, not Policy or Provider",
    "P = dataclasses.replace(BASE, writes={})\n": "dataclasses.replace can change a declared write unseen",
    'P = ig.Provider(NAME, "k", "t", "u", (), reads={}, test=None, headers=None)\n': "a Provider's name must be a literal",
    'P = ig.Provider("n", "k", "t", "u", (), reads={}, test=None, headers=None, writes=W)\n':
        "n's writes and post_reads must be literals",
    # Renamed imports and second names resolve to what they are bound to.
    'from gtm_stack.core import Policy as Pol\n\nP = Pol({}, {"crm": frozenset({"x"})})\n':
        "pass ['writes'] to Policy by keyword",
    "Pol = g.Policy\n": "a second name for Policy or Provider hides its calls",
    "from dataclasses import replace as r\n\nP = r(BASE, writes={})\n": "dataclasses.replace can change a declared write unseen",
}


@pytest.mark.planted(criterion=3)
@pytest.mark.parametrize(("code", "problem"), HIDDEN.items())
def test_planted_write_hidden_from_the_detector(copy: Path, code: str, problem: str) -> None:
    write(copy, "src/gtm_stack/crm/hidden.py", "import dataclasses\n\nfrom gtm_stack import connections as ig\n"
          "from gtm_stack import core as g\n\n" + code)  # fmt: skip
    assert problem in found(copy)


@pytest.mark.planted(criterion=3)
def test_planted_renamed_keyword_breaks_the_detector_loudly(copy: Path) -> None:
    """The detector matches the field names `writes` and `post_reads`; renaming one is a change to the detector."""
    edit(copy, "src/gtm_stack/core/__init__.py", "    writes: Mapping[str, frozenset[str]] = field(",
         "    changes: Mapping[str, frozenset[str]] = field(")  # fmt: skip
    assert "Policy has no field 'writes': a renamed field is a change to this detector (scripts/standards.py)" in \
        s.check_declarations(copy)


@pytest.mark.planted(criterion=3)
def test_planted_stale_listing(copy: Path) -> None:
    edit(copy, "tests/standards/writes.toml", "writes = [\n", 'writes = [\n    "crm.retired",\n')
    assert found(copy) == ["writes crm.retired is listed but no longer declared"]


def test_the_detector_needs_its_classes() -> None:
    with pytest.raises(LookupError, match="no class Nothing"):
        s._fields(ROOT, "src/gtm_stack/core/__init__.py", "Nothing")


def boom(a: g.Action) -> bool:
    raise RuntimeError("approval service down")


APPROVERS: list[tuple[Callable[[g.Action], bool] | None, str]] = [
    (None, "not_approved"), (lambda a: False, "not_approved"), (boom, "approver_error")]


@pytest.mark.parametrize("name", LISTED["writes"])
@pytest.mark.parametrize(("approve", "outcome"), APPROVERS)
def test_every_listed_write_needs_a_yes(name: str, approve: Callable[[g.Action], bool] | None,
                                        outcome: str) -> None:  # fmt: skip
    system, op = name.split(".", 1)
    audit, ran = g.ListAudit(), list[object]()
    policy = g.Policy(reads={}, writes={system: frozenset({op})})
    with pytest.raises(g.GuardRefused) as err:
        g.guarded(policy, audit=audit, approve=approve)(ran.append)(g.Action(system, op, "POST", "/x"))
    assert err.value.result.rule_id == "GG6"
    assert ran == [] and [(r["decision"], r["outcome"]) for r in audit.records] == [("deny", outcome)]
    g.guarded(policy, audit=audit, approve=lambda a: True)(ran.append)(g.Action(system, op, "POST", "/x"))
    assert len(ran) == 1 and audit.records[-1]["outcome"] == "allowed"


def test_records_from_before_the_outcome_field_read_as_unknown_never_allowed() -> None:
    old = {"decision": "allow", "rule_id": "GG6", "system": "crm", "operation": "assign_lead"}
    assert g.outcome_of(old) == "unknown"
    assert g.outcome_of(old | {"outcome": "approved?"}) == "unknown"
    assert g.outcome_of(old | {"outcome": "approver_error"}) == "approver_error"


@pytest.mark.planted(criterion=3)
def test_planted_write_added_after_the_policy_is_built() -> None:
    """A write slipped into a built Policy or Provider (`policy.post_reads["crm"] = ...`) is refused."""
    from gtm_stack import connections as ig
    from gtm_stack import enrichment  # noqa: F401  (registers its providers)

    policy = g.Policy(reads={"crm": frozenset({"get"})}, targets={"crm.get": "https://crm.test/"})
    for name in ("reads", "writes", "post_reads", "targets"):
        with pytest.raises(TypeError):
            getattr(policy, name)["crm"] = frozenset({"delete_contact"})
    assert policy.reads["crm"] == frozenset({"get"})
    provider = next(iter(ig.REGISTRY.values()))  # any one: they share the one class
    for name in ("reads", "writes"):
        with pytest.raises(TypeError):
            getattr(provider, name)["delete_contact"] = "/contacts"
    assert isinstance(provider.post_reads, frozenset)


@pytest.mark.planted(criterion=3)
def test_planted_write_declared_in_a_script(copy: Path) -> None:
    write(copy, "scripts/one_off.py", "from gtm_stack import core as g\n\n"
          'P = g.Policy(reads={}, writes={"crm": frozenset({"merge_contacts"})})\n')  # fmt: skip
    assert "writes crm.merge_contacts is declared in code but not listed" in found(copy)
