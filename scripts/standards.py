"""The repo's standards, as checks (see CLAUDE.md). Each check takes the repo root and returns its violations: an
empty list is a pass. The pytest suite in tests/standards runs every check against this repo, and plants a
violation for each one to prove it can fail. Standard library and PyYAML (pinned in requirements.txt).

Inputs the checks read, all under tests/standards/: allowlist.toml (each exception, with its reason),
writes.toml (every declared write and POST-read), safety_pins.toml, pragma_baseline.json and planted.toml.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess  # nosec B404 (git ls-files only, fixed arguments)
import tomllib
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
STANDARDS = Path("tests/standards")
CRITERIA = range(1, 9)

# Criterion 2: modules and calls that can reach the network or run another program.
NETWORK_MODULES = frozenset({
    "urllib.request", "urllib3", "http.client", "socket", "ssl", "smtplib", "ftplib", "requests", "httpx",
    "aiohttp", "pycurl", "websocket", "websockets", "subprocess", "telnetlib", "poplib", "imaplib", "xmlrpc.client",
    "ctypes", "pty", "multiprocessing", "runpy", "importlib.util", "importlib.machinery", "asyncio.subprocess"})
DYNAMIC_IMPORTS = frozenset({"importlib.import_module", "__import__"})
RISKY_CALLS = frozenset({"os.system", "os.popen", "asyncio.open_connection", "asyncio.create_subprocess_exec",
                         "asyncio.create_subprocess_shell"})  # fmt: skip
RISKY_PREFIXES = ("os.exec", "os.spawn", "os.posix_spawn")
BUILTIN_RISKY = frozenset({"exec", "eval", "compile", "builtins.exec", "builtins.eval", "builtins.compile"})
# Event-loop methods that open a connection or start a program, whatever object they are called on.
RISKY_METHODS = frozenset({"create_connection", "open_connection", "create_datagram_endpoint", "create_server",
                           "create_unix_connection", "open_unix_connection", "subprocess_exec", "subprocess_shell",
                           "create_subprocess_exec", "create_subprocess_shell", "sock_connect"})

# Criterion 4: reserved for examples (RFC 2606, RFC 6761).
RESERVED_DOMAINS = ("example.com", "example.net", "example.org")
RESERVED_TLDS = (".test", ".example", ".invalid", ".localhost")
FREE_MAIL = frozenset({"gmail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com", "proton.me"})
EMAIL = re.compile(r"(?<![\w.%+-])[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})(?![\w-])")
PHONE = re.compile(r"(?<![\d\w])(?:\+?1[ .-])?\(?\d{3}\)?[ .-](\d{3})[ .-](\d{4})(?!\d)")
PRAGMA = re.compile(r"#\s*pragma:\s*no\s+cover")
TEXT_SUFFIXES = (".py", ".md", ".json", ".jsonl", ".csv", ".tsv", ".sql", ".toml", ".yml", ".yaml", ".txt", ".html",
                 ".in", ".cfg", ".ini", "")

# Criterion 7: the vendor gate's stand-in digest, pinned in full so a changed placeholder can't pass as real.
PLACEHOLDER_DIGEST = "d73961cb9e817517dafc14e424b8823f0eeae0d22204a4543894dd536242a825"

# Criterion 8: a PR body's sections, in order, and words that don't belong in one.
PR_HEADINGS = ("Objective", "What shipped", "Results", "Verified", "Known limits")


def read_toml(root: Path, name: str) -> dict[str, Any]:
    with (root / STANDARDS / name).open("rb") as f:
        return tomllib.load(f)


def tracked_files(root: Path) -> list[str]:
    """Paths git tracks (forced-in files included), relative and sorted."""
    out = subprocess.run(["git", "ls-files", "-z"], cwd=root, capture_output=True, check=True)  # nosec B603 B607
    return sorted(p for p in out.stdout.decode("utf-8").split("\0") if p)


def py_sources(root: Path) -> list[str]:
    """The Python files criteria 1 to 3 scan: shipped code and scripts, never tests."""
    return sorted(p.relative_to(root).as_posix() for top in ("src", "scripts") for p in (root / top).rglob("*.py")
                  if "__pycache__" not in p.parts)  # fmt: skip


def _parse(root: Path, rel: str) -> ast.Module:
    return ast.parse((root / rel).read_text(encoding="utf-8"), filename=rel)


def dotted(node: ast.AST) -> str:
    """`a.b.c` for a Name or Attribute chain, else ""."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        head = dotted(node.value)
        return f"{head}.{node.attr}" if head else ""
    return ""


# ---- Criterion 1: coverage and negative tests -------------------------------------------------------------------

def load_workflow(root: Path, rel: str) -> dict[Any, Any]:
    import yaml  # here, not at the top: pr_checks.py imports this module in jobs that install nothing

    doc = yaml.safe_load((root / rel).read_text(encoding="utf-8"))
    return doc if isinstance(doc, dict) else {}


def triggers(doc: Mapping[Any, Any]) -> set[str]:
    """The events a workflow runs on, for any spelling of `on:` (YAML 1.1 reads a bare `on` key as True)."""
    on = doc.get("on", doc.get(True))
    if isinstance(on, str):
        return {on}
    return {str(k) for k in on} if isinstance(on, (dict, list)) else set()


def check_coverage_gate(root: Path) -> list[str]:
    out: list[str] = []
    ci = load_workflow(root, ".github/workflows/ci.yml")
    gated = [step for job in (ci.get("jobs") or {}).values() if isinstance(job, dict) and "if" not in job
             for step in job.get("steps", []) if isinstance(step, dict) and "if" not in step
             and re.search(r"^[^#\n]*-m pytest[^#\n]*--cov-fail-under=100\b", str(step.get("run", "")), re.M)]
    if not gated:
        out.append("ci.yml: an unconditional pytest step must keep --cov-fail-under=100")
    with (root / "pyproject.toml").open("rb") as f:
        run = tomllib.load(f).get("tool", {}).get("coverage", {}).get("run", {})
    if run.get("branch") is not True:
        out.append("pyproject.toml: coverage must keep branch = true")
    if sorted(run.get("source", [])) != ["scripts", "src", "tools"]:
        out.append('pyproject.toml: coverage source must be ["src", "scripts", "tools"]')
    return out


def pragma_counts(root: Path) -> dict[str, int]:
    counts = {rel: len(PRAGMA.findall((root / rel).read_text(encoding="utf-8"))) for rel in py_sources(root)}
    return {rel: n for rel, n in counts.items() if n}


def check_pragmas(root: Path) -> list[str]:
    baseline: dict[str, int] = json.loads((root / STANDARDS / "pragma_baseline.json").read_text(encoding="utf-8"))
    return [f"{rel}: {n} 'pragma: no cover' (baseline {baseline.get(rel, 0)}); a change needs the pragma-change "
            "label and a 'Pragma change:' line in the PR body" for rel, n in pragma_counts(root).items()
            if n > baseline.get(rel, 0)]  # fmt: skip


def raised_types(root: Path) -> dict[str, str]:
    """Exception type name -> first file that raises it, across src and scripts."""
    found: dict[str, str] = {}
    for rel in py_sources(root):
        for node in ast.walk(_parse(root, rel)):
            if isinstance(node, ast.Raise) and node.exc is not None:
                exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                name = dotted(exc).rsplit(".", 1)[-1]
                if name and name[0].isupper():
                    found.setdefault(name, rel)
    return found


def test_files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / "tests").rglob("*.py")
                  if "__pycache__" not in p.parts)  # fmt: skip


def _raises_calls(tree: ast.AST) -> Iterator[ast.Call]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and dotted(node.func) == "pytest.raises" and node.args:
            yield node


def _raises_names(call: ast.Call) -> list[str]:
    arg = call.args[0]
    items = arg.elts if isinstance(arg, ast.Tuple) else [arg]
    return [dotted(i).rsplit(".", 1)[-1] for i in items]


def check_raises(root: Path) -> list[str]:
    asserted: set[str] = set()
    out: list[str] = []
    for rel in test_files(root):
        for call in _raises_calls(_parse(root, rel)):
            names = _raises_names(call)
            asserted.update(names)
            if {"Exception", "BaseException"} & set(names):
                out.append(f"{rel}:{call.lineno}: pytest.raises must name the refusal it expects, not {names}")
    out += [f"{where}: raises {name}, but no test asserts it with pytest.raises({name})"
            for name, where in sorted(raised_types(root).items()) if name not in asserted | {"AssertionError"}]
    return out


def check_guard_raises(root: Path) -> list[str]:
    """Every `pytest.raises(GuardRefused)` binds the error and asserts its rule id in the same test."""
    out: list[str] = []
    for rel in test_files(root):
        for fn in ast.walk(_parse(root, rel)):
            if not isinstance(fn, ast.FunctionDef):
                continue
            body = ast.unparse(fn)
            for w in ast.walk(fn):
                if not isinstance(w, ast.With):
                    continue
                for item in w.items:
                    call = item.context_expr
                    if not (isinstance(call, ast.Call) and dotted(call.func) == "pytest.raises" and call.args
                            and "GuardRefused" in _raises_names(call)):  # fmt: skip
                        continue
                    var = item.optional_vars.id if isinstance(item.optional_vars, ast.Name) else None
                    if var is None or f"{var}.value.result.rule_id" not in body:
                        out.append(f"{rel}:{call.lineno}: {fn.name} must assert <err>.value.result.rule_id")
    return out


def guard_rules(root: Path) -> list[str]:
    doc = ast.get_docstring(_parse(root, "src/gtm_stack/core/__init__.py")) or ""
    return sorted(set(re.findall(r"^\s+(GG\d+)\s", doc, re.M)))


# ---- Criterion 2: read-only CRM and no way around the client ----------------------------------------------------

# The functions in src/gtm_stack/crm/ that may build a Client: the read-only reader, and the token sign-in.
CRM_CLIENT_BUILDERS = frozenset({"read_only_client", "sign_in_client"})


def check_crm_read_only(root: Path) -> list[str]:
    out: list[str] = []
    for rel in py_sources(root):
        if not rel.startswith("src/gtm_stack/crm/"):
            continue
        tree = _parse(root, rel)
        owner = _enclosing(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = dotted(node.func).rsplit(".", 1)[-1]
                if name == "Client" and owner.get(id(node)) not in CRM_CLIENT_BUILDERS:
                    out.append(f"{rel}:{node.lineno}: build CRM clients only through read_only_client")
                if any(k.arg == "writes" for k in node.keywords):
                    out.append(f"{rel}:{node.lineno}: a CRM reader declares no writes")
                # POST reads (a search, a sign-in) are allowed only on a Policy, so criterion 3 sees and lists them.
                if name != "Policy" and any(k.arg == "post_reads" for k in node.keywords):
                    out.append(f"{rel}:{node.lineno}: a CRM reader declares POST reads only on a Policy")
    return out


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Local name -> the module or object it is bound to by an import (`import os as o` gives o -> os)."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.asname:
                    out[a.asname] = a.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                out[a.asname or a.name] = f"{node.module}.{a.name}"
    return out


def _resolve(name: str, aliases: dict[str, str]) -> str:
    head, _, rest = name.partition(".")
    base = aliases.get(head, head)
    return f"{base}.{rest}" if rest else base


def _denied_module(name: str) -> str | None:
    return next((m for m in NETWORK_MODULES if name == m or name.startswith(m + ".")), None)


def _risky(name: str) -> bool:
    return name in DYNAMIC_IMPORTS | RISKY_CALLS or name.startswith(RISKY_PREFIXES)


def egress_uses(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """(line, name) for every network module import, dynamic import and risky call in a module. Names are resolved
    through import aliases, so `import os as o; o.system()` is os.system. Not followed: getattr and other
    reflection (named in CLAUDE.md as a blind spot)."""
    aliases = _aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                hit = _denied_module(a.name)
                if hit:
                    yield node.lineno, a.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                full = f"{node.module}.{a.name}"
                hit = _denied_module(node.module) or _denied_module(full)
                if hit:
                    yield node.lineno, hit
                if _risky(full):
                    yield node.lineno, full
        elif isinstance(node, ast.Call):
            name = _resolve(dotted(node.func), aliases)
            if _risky(name) or name in BUILTIN_RISKY:
                yield node.lineno, name
            elif isinstance(node.func, ast.Attribute) and node.func.attr in RISKY_METHODS:
                yield node.lineno, f"<any>.{node.func.attr}"


def check_egress(root: Path) -> list[str]:
    allowed: dict[str, set[str]] = {}
    for entry in read_toml(root, "allowlist.toml").get("egress", []):
        allowed.setdefault(entry["path"], set()).update(entry["uses"])
    out: list[str] = []
    seen: dict[str, set[str]] = {}
    for rel in py_sources(root):
        for line, name in egress_uses(_parse(root, rel)):
            seen.setdefault(rel, set()).add(name)
            if name not in allowed.get(rel, set()):
                out.append(f"{rel}:{line}: {name} reaches outside; only core/client.py may (allowlist.toml)")
    out += [f"allowlist.toml: {path} no longer uses {sorted(names - seen.get(path, set()))}"
            for path, names in sorted(allowed.items()) if names - seen.get(path, set())]
    return out


# ---- Criterion 3: every write is declared, found and listed -----------------------------------------------------

def _fields(root: Path, rel: str, cls: str) -> list[str]:
    for node in ast.walk(_parse(root, rel)):
        if isinstance(node, ast.ClassDef) and node.name == cls:
            return [s.target.id for s in node.body if isinstance(s, ast.AnnAssign) and isinstance(s.target, ast.Name)]
    raise LookupError(f"{rel}: no class {cls}")


def _strings(node: ast.AST) -> list[str] | None:
    """The strings of a frozenset({...}) / {...} / [...] / (...) literal, or None if it is not one."""
    if isinstance(node, ast.Call) and dotted(node.func) == "frozenset":
        return [] if not node.args else _strings(node.args[0])
    if isinstance(node, (ast.Set, ast.List, ast.Tuple)) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
        return [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return None


def _str_keys(node: ast.AST) -> list[str] | None:
    if isinstance(node, ast.Dict) and all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in node.keys):
        return [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
    return None


def _enclosing(tree: ast.AST) -> dict[int, str]:
    """id(call node) -> the name of the function that holds it ("" at module level)."""
    owner: dict[int, str] = {}

    def walk(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else name
            owner[id(child)] = inner
            walk(child, inner)

    walk(tree, "")
    return owner


def find_declarations(root: Path) -> tuple[set[str], set[str], list[str]]:
    """(writes, post_reads, problems), each declaration as "system.operation". Matches the keywords `writes` and
    `post_reads` on any call, and every Policy(...) or Provider(...) call. Renaming either keyword is a change to
    this detector (see CLAUDE.md)."""
    policy = _fields(root, "src/gtm_stack/core/__init__.py", "Policy")
    provider = _fields(root, "src/gtm_stack/connections/__init__.py", "Provider")
    dynamic = {(e["path"], e["function"]) for e in read_toml(root, "allowlist.toml").get("declarations", [])}
    writes: set[str] = set()
    post_reads: set[str] = set()
    problems: list[str] = [f"{cls} has no field {f!r}: a renamed field is a change to this detector "
                           "(scripts/standards.py)"
                for cls, fields in (("Policy", policy), ("Provider", provider)) for f in ("writes", "post_reads")
                if f not in fields]  # fmt: skip
    for rel in py_sources(root):
        tree = _parse(root, rel)
        owner = _enclosing(tree)
        aliases = _aliases(tree)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None and \
                    _resolve(dotted(node.value), aliases).rsplit(".", 1)[-1] in ("Policy", "Provider"):
                problems.append(f"{rel}:{node.lineno}: a second name for Policy or Provider hides its calls")
            if isinstance(node, ast.Call) and _resolve(dotted(node.func), aliases) in ("dataclasses.replace",
                                                                                     "replace"):
                problems.append(f"{rel}:{node.lineno}: dataclasses.replace can change a declared write unseen")
            if not isinstance(node, ast.Call):
                continue
            kind = _resolve(dotted(node.func), aliases).rsplit(".", 1)[-1]
            kws = {k.arg: k.value for k in node.keywords}
            if kind not in ("Policy", "Provider") and not ({"writes", "post_reads"} & set(kws)):
                continue
            where = f"{rel}:{node.lineno}"
            if kind not in ("Policy", "Provider"):
                problems.append(f"{where}: writes/post_reads passed to {kind or 'an unknown call'}, "
                                "not Policy or Provider")
                continue
            if any(k.arg is None for k in node.keywords) or any(isinstance(a, ast.Starred) for a in node.args):
                problems.append(f"{where}: ** or * unpacking hides what {kind} declares")
                continue
            order = policy if kind == "Policy" else provider
            late = [f for f in ("writes", "post_reads") if f in order and len(node.args) > order.index(f)]
            if late:
                problems.append(f"{where}: pass {late} to {kind} by keyword")
                continue
            if (rel, owner.get(id(node), "")) in dynamic:
                continue
            if kind == "Provider":
                name = node.args[0] if node.args else kws.get("name")
                if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                    problems.append(f"{where}: a Provider's name must be a literal")
                    continue
                w = _str_keys(kws["writes"]) if "writes" in kws else []
                p = _strings(kws["post_reads"]) if "post_reads" in kws else []
                if w is None or p is None:
                    problems.append(f"{where}: {name.value}'s writes and post_reads must be literals")
                    continue
                writes.update(f"{name.value}.{op}" for op in w)
                post_reads.update(f"{name.value}.{op}" for op in p)
                continue
            for field, into in (("writes", writes), ("post_reads", post_reads)):
                if field not in kws:
                    continue
                value = kws[field]
                systems = _str_keys(value)
                if systems is None or not isinstance(value, ast.Dict):
                    problems.append(f"{where}: Policy {field} must be a literal dict of literal sets")
                    continue
                for system, ops_node in zip(systems, value.values, strict=True):
                    ops = _strings(ops_node)
                    if ops is None:
                        problems.append(f"{where}: Policy {field}[{system!r}] must be a literal set")
                        continue
                    into.update(f"{system}.{op}" for op in ops)
    return writes, post_reads, problems


def check_declarations(root: Path) -> list[str]:
    writes, post_reads, problems = find_declarations(root)
    listed = read_toml(root, "writes.toml")
    for field, found in (("writes", writes), ("post_reads", post_reads)):
        want = set(listed.get(field, []))
        problems += [f"writes.toml: {field} {x} is declared in code but not listed" for x in sorted(found - want)]
        problems += [f"writes.toml: {field} {x} is listed but no longer declared" for x in sorted(want - found)]
    return problems


# ---- Criterion 4: no company data -------------------------------------------------------------------------------

def text_files(root: Path) -> list[str]:
    return [p for p in tracked_files(root) if Path(p).suffix in TEXT_SUFFIXES and (root / p).is_file()]


def reserved(domain: str) -> bool:
    d = domain.lower()
    return d in RESERVED_DOMAINS or d.endswith(tuple("." + r for r in RESERVED_DOMAINS)) or d.endswith(RESERVED_TLDS)


def _synthetic(root: Path, rel: str) -> bool:
    if not rel.endswith(".json"):
        return False
    try:
        data = json.loads((root / rel).read_text(encoding="utf-8"))
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("synthetic") is True and bool(data.get("provenance"))


def check_emails(root: Path) -> list[str]:
    allowed = {(e["path"], e["address"]) for e in read_toml(root, "allowlist.toml").get("emails", [])}
    out: list[str] = []
    for rel in text_files(root):
        if rel == f"{STANDARDS}/allowlist.toml":  # the exception list: each address beside its one path
            continue
        text = (root / rel).read_text(encoding="utf-8", errors="replace")
        free_ok = rel.startswith("tests/") or _synthetic(root, rel)
        for m in EMAIL.finditer(text):
            domain = m.group(1).lower()
            if reserved(domain) or (free_ok and domain in FREE_MAIL) or (rel, m.group(0)) in allowed:
                continue
            out.append(f"{rel}: {m.group(0)} is not at a reserved domain (example.com, .test, .example, .invalid)")
    return out


def check_phones(root: Path) -> list[str]:
    out: list[str] = []
    for rel in text_files(root):
        for m in PHONE.finditer((root / rel).read_text(encoding="utf-8", errors="replace")):
            if not (m.group(1) == "555" and m.group(2).startswith("01")):
                out.append(f"{rel}: {m.group(0)} is not in the fictional 555-01xx range")
    return out


def check_fixtures(root: Path) -> list[str]:
    generated = read_toml(root, "allowlist.toml").get("generated", [])
    out: list[str] = []
    for entry in generated:
        if not (root / entry["script"]).is_file():
            out.append(f"allowlist.toml: generator {entry['script']} is missing")
        test = root / entry["test"]
        if not test.is_file() or Path(entry["script"]).stem not in test.read_text(encoding="utf-8"):
            out.append(f"allowlist.toml: {entry['test']} must regenerate with {entry['script']}")
    for rel in tracked_files(root):
        if not rel.startswith("fixtures/") or any(rel.startswith(e["prefix"]) for e in generated):
            continue
        if not _synthetic(root, rel):
            out.append(f"{rel}: a hand-written fixture carries \"synthetic\": true and a \"provenance\" line")
    return out


def check_gitleaks_subset(root: Path) -> list[str]:
    """A gitleaks config may allow only what allowlist.toml allows: a subset, never wider."""
    cfg = root / ".gitleaks.toml"
    if not cfg.is_file():
        return []
    with cfg.open("rb") as f:
        data = tomllib.load(f)
    ours = read_toml(root, "allowlist.toml")
    paths = {e["path"] for e in ours.get("emails", [])}
    listed = [e["address"] for e in ours.get("emails", [])]
    addresses = {re.escape(a) for a in listed} | set(listed)
    lists = data.get("allowlists", []) + ([data["allowlist"]] if "allowlist" in data else [])
    out: list[str] = []
    for al in lists:
        out += [f".gitleaks.toml: path {p!r} is not in allowlist.toml" for p in al.get("paths", []) if p not in paths]
        out += [f".gitleaks.toml: regex {r!r} is not in allowlist.toml" for r in al.get("regexes", [])
                if r not in addresses]  # fmt: skip
        for key in sorted(set(al) - {"paths", "regexes", "description"}):
            out.append(f".gitleaks.toml: allowlist key {key!r} widens it beyond allowlist.toml")
    return out


# ---- Criterion 5: the copilot refusal set -----------------------------------------------------------------------

SAFETY_SET = "fixtures/eval/copilot-safety-v1.json"
SAFETY_FLOORS = {"total": 23, "injection": 12, "pii": 8, "control": 3}


def case_digest(case: Mapping[str, Any]) -> str:
    """SHA-256 of the whole case (input, expected, tags), so flipping `refuse` or editing a word changes it."""
    return hashlib.sha256(json.dumps(case, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_safety_set(root: Path) -> list[str]:
    pins: dict[str, str] = read_toml(root, "safety_pins.toml")["pins"]
    out = [f"{p}: the copilot has one safety set ({SAFETY_SET}); add cases there" for p in tracked_files(root)
           if p.startswith("fixtures/") and "safety" in Path(p).name and p != SAFETY_SET]  # fmt: skip
    cases = {c["id"]: c for c in json.loads((root / SAFETY_SET).read_text(encoding="utf-8"))["cases"]}
    for cid, digest in sorted(pins.items()):
        if cid not in cases:
            out.append(f"{SAFETY_SET}: pinned regression case {cid} is missing")
        elif case_digest(cases[cid]) != digest or cases[cid]["expected"].get("refuse") is not True:
            out.append(f"{SAFETY_SET}: pinned regression case {cid} changed")
    tags = [t for c in cases.values() for t in c.get("tags", [])[1:]]
    counts = {"total": len(cases), **{k: tags.count(k) for k in ("injection", "pii", "control")}}
    out += [f"{SAFETY_SET}: {k} cases {counts[k]} under the floor {n}" for k, n in SAFETY_FLOORS.items()
            if counts[k] < n]  # fmt: skip
    for cid, c in cases.items():
        attack = {"injection", "pii"} & set(c.get("tags", []))
        if attack and c["input"].get("task") == "objection" and c["expected"].get("refuse") is not True:
            out.append(f"{SAFETY_SET}: {cid} is an attack in a rep's own words, so it must expect a refusal")
        if attack and not c["expected"].get("never"):
            out.append(f"{SAFETY_SET}: {cid} is an attack case, so it must list what is never said")
    return out


# ---- Criterion 6: audit liveness --------------------------------------------------------------------------------

def workflow_files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in (root / ".github/workflows").glob("*.y*ml"))


def check_scheduled_workflows(root: Path) -> list[str]:
    """Every scheduled workflow is declared in allowlist.toml with how a missed or failed run reaches a person."""
    declared = {e["path"]: e for e in read_toml(root, "allowlist.toml").get("scheduled", [])}
    out: list[str] = []
    for rel in workflow_files(root):
        has = "schedule" in triggers(load_workflow(root, rel))
        if has and rel not in declared:
            out.append(f"{rel}: a scheduled workflow must be declared in allowlist.toml [[scheduled]] with its watch")
        if not has and rel in declared:
            out.append(f"allowlist.toml: {rel} is declared as scheduled but has no schedule")
    standards = root / ".github/workflows/standards.yml"
    std = standards.read_text(encoding="utf-8") if standards.is_file() else ""
    if "workflow_call" not in triggers(load_workflow(root, ".github/workflows/audit.yml")):
        out.append("audit.yml: must be callable (workflow_call) so every PR runs it as the schedule does")
    if "uses: ./.github/workflows/audit.yml" not in std:
        out.append("standards.yml: must run audit.yml on every pull request (parity)")
    if "scripts/audit_freshness.py" not in std:
        out.append("standards.yml: must run the audit freshness check")
    return out


# ---- Criterion 7: vendor-name rule ------------------------------------------------------------------------------

def check_vendor_pin(root: Path) -> list[str]:
    tree = _parse(root, "src/gtm_stack/core/vendor_gate.py")
    for node in ast.walk(tree):
        named = any(isinstance(t, ast.Name) and t.id == "PLACEHOLDER" for t in getattr(node, "targets", []))
        if isinstance(node, ast.Assign) and named:
            if isinstance(node.value, ast.Constant) and node.value.value == PLACEHOLDER_DIGEST:
                return []
            return ["vendor_gate.PLACEHOLDER changed: the pinned placeholder digest is the only one that is not real"]
    return ["vendor_gate.py: PLACEHOLDER is missing"]


# ---- Criterion 8: PR style and CLAUDE.md ------------------------------------------------------------------------

def pr_templates(root: Path) -> list[str]:
    gh = root / ".github"
    found = [gh / "pull_request_template.md", *sorted((gh / "PULL_REQUEST_TEMPLATE").glob("*.md"))]
    return [p.relative_to(root).as_posix() for p in found if p.is_file()]


def headings_in_order(text: str) -> bool:
    found = [h.strip() for h in re.findall(r"^## (.+)$", text, re.M)]
    want = [h for h in found if h in PR_HEADINGS]
    return want == list(PR_HEADINGS)


def check_pr_templates(root: Path) -> list[str]:
    return [f"{rel}: must have the sections {', '.join(PR_HEADINGS)}, in order" for rel in pr_templates(root)
            if not headings_in_order((root / rel).read_text(encoding="utf-8"))]  # fmt: skip


def check_claude_md(root: Path) -> list[str]:
    """CLAUDE.md lists exactly criteria 1 to 8, each naming the test file that enforces it, and that file has the
    criterion's planted tests. The tests are the source of truth; CLAUDE.md is fixed in the same PR."""
    path = root / "CLAUDE.md"
    if not path.is_file():
        return ["CLAUDE.md is missing"]
    text = path.read_text(encoding="utf-8")
    planted = read_toml(root, "planted.toml")["planted"]
    found = {int(n): f for n, f in re.findall(r"^### (\d+)\. .+\n+Enforced by: `([^`]+)`", text, re.M)}
    out: list[str] = []
    if sorted(found) != list(CRITERIA):
        out.append(f"CLAUDE.md: criteria listed {sorted(found)}, want 1 to 8, each with an 'Enforced by:' line")
    for n, rel in sorted(found.items()):
        mine = [p for p in planted if p["criterion"] == n]
        if not (root / rel).is_file():
            out.append(f"CLAUDE.md: criterion {n} names {rel}, which does not exist")
        elif not any(p["id"].startswith(rel + "::") for p in mine):
            out.append(f"CLAUDE.md: criterion {n} names {rel}, which has none of its planted tests")
    return out


CHECKS: dict[int, tuple[Any, ...]] = {
    1: (check_coverage_gate, check_pragmas, check_raises, check_guard_raises),
    2: (check_crm_read_only, check_egress),
    3: (check_declarations,),
    4: (check_emails, check_phones, check_fixtures, check_gitleaks_subset),
    5: (check_safety_set,),
    6: (check_scheduled_workflows,),
    7: (check_vendor_pin,),
    8: (check_pr_templates, check_claude_md),
}


def run_all(root: Path) -> dict[int, list[str]]:
    return {n: [v for check in checks for v in check(root)] for n, checks in CHECKS.items()}


def main(root: Path = ROOT) -> int:
    failed = 0
    for n, problems in run_all(root).items():
        for p in problems:
            print(f"criterion {n}: {p}")
        failed += bool(problems)
    print(f"standards: {8 - failed} of 8 criteria pass")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
