"""The module rules in src/gtm_stack/README.md: each folder is one job, and code only uses the layers below it.

A module may import a module in a lower layer. Inside a layer, only the pairs in SAME_LAYER are allowed, and
workflows never import each other. Imports inside functions count too, so a rule can't be dodged by importing late.
"""

import ast
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "gtm_stack"
LAYERS = (
    ("foundation", ("core", "data", "quality", "evals")),
    ("connectors", ("crm", "crm_writeback", "connections", "enrichment", "calendar_booking", "email_sending", "ai_model")),
    ("brains", ("scoring", "copilot")),
    ("workflows", ("outbound", "reliability", "inbound", "revenue")),
    ("commands", ("cli",)),
)
SAME_LAYER = {
    ("quality", "core"),  # duplicate detection's merges go through the guard
    ("evals", "quality"),  # the eval harness reuses the data-quality check result and schema
    ("enrichment", "connections"),  # each bring-your-own connector plugs into the shared connect/test/toggle
    ("calendar_booking", "connections"),
    ("email_sending", "connections"),
    ("ai_model", "connections"),
    ("crm_writeback", "connections"),  # write-back connects, tests and turns on like any of the business's accounts
    ("crm_writeback", "crm"),  # the sync mapping's field-name rules and the Salesforce host check
}
LAYER = {m: i for i, (_, mods) in enumerate(LAYERS) for m in mods}


def imported(source: str) -> set[str]:
    """The gtm_stack modules a file imports, at any depth in the file."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "gtm_stack":
            parts = node.module.split(".")
            found |= {parts[1]} if len(parts) > 1 else {a.name for a in node.names}
        elif isinstance(node, ast.Import):
            found |= {a.name.split(".")[1] for a in node.names if a.name.startswith("gtm_stack.")}
    return found


def violations(files: Mapping[str, str]) -> list[str]:
    """`files` maps a module-relative path (crm/hubspot.py) to its source."""
    out = []
    for path, source in sorted(files.items()):
        mod = path.split("/", 1)[0]
        for dep in sorted(imported(source) - {mod}):
            if mod not in LAYER or dep not in LAYER:
                out.append(f"{path}: {mod if mod not in LAYER else dep} is in no layer")
            elif LAYER[dep] > LAYER[mod] or (LAYER[dep] == LAYER[mod] and (mod, dep) not in SAME_LAYER):
                out.append(f"{path}: {mod} may not import {dep}")
    return out


def package_files() -> dict[str, str]:
    return {p.relative_to(PACKAGE).as_posix(): p.read_text(encoding="utf-8") for p in PACKAGE.glob("*/**/*.py")}


def test_every_module_follows_the_layer_rules() -> None:
    assert violations(package_files()) == []


def test_every_folder_is_in_exactly_one_layer() -> None:
    folders = {p.name for p in PACKAGE.iterdir() if p.is_dir() and (p / "__init__.py").exists()}
    listed = [m for _, mods in LAYERS for m in mods]
    assert sorted(listed) == sorted(folders) and len(listed) == len(set(listed))


def test_the_old_build_and_package_folders_stay_gone() -> None:
    assert not (ROOT / "builds").exists() and not (ROOT / "packages").exists()


def test_the_readme_lists_every_layer_in_order() -> None:
    readme = (PACKAGE / "README.md").read_text(encoding="utf-8")
    rows = [line for line in readme.splitlines() if line.split("|")[1:2] and line.split("|")[1].strip().isdigit()]
    assert [r.split("|")[1].strip() for r in rows] == [str(i + 1) for i in range(len(LAYERS))]
    for row, (_, mods) in zip(rows, LAYERS, strict=True):
        assert all(f"`{m}`" in row for m in mods)


def test_the_rules_catch_each_kind_of_violation() -> None:
    assert violations({"crm/x.py": "from gtm_stack import copilot"}) == ["crm/x.py: crm may not import copilot"]
    assert violations({"inbound/x.py": "def f():\n    from gtm_stack import outbound\n"}) == [
        "inbound/x.py: inbound may not import outbound"]  # fmt: skip
    assert violations({"core/x.py": "import gtm_stack.quality.checks"}) == ["core/x.py: core may not import quality"]
    assert violations({"crm/x.py": "from gtm_stack.enrichment import STAGES"}) == [
        "crm/x.py: crm may not import enrichment"]  # fmt: skip
    assert violations({"newthing/x.py": "from gtm_stack import core"}) == ["newthing/x.py: newthing is in no layer"]
    assert violations({"crm/x.py": "from gtm_stack import mystery"}) == ["crm/x.py: mystery is in no layer"]


def test_the_rules_allow_downward_and_listed_imports() -> None:
    ok = {"inbound/x.py": "from gtm_stack import copilot, enrichment, scoring\nimport json",
          "enrichment/x.py": "from gtm_stack import connections as ig\nfrom gtm_stack.core.client import Client",
          "evals/x.py": "from gtm_stack.quality.checks import CheckResult",
          "crm/hubspot.py": "from gtm_stack import crm",
          "cli/x.py": "import gtm_stack.inbound"}  # fmt: skip
    assert violations(ok) == []
