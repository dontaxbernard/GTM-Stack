# Readiness review: Codebase Details Goldfish

Mode: REVIEW. Target: "## Implementation Plan" of `docs/designs/01-duplicate-detection.md` (lines 72-104), extract at `reports/detailed_range.md`.
Standard: Implementation Readiness Standard (zero-decision rule, file boundary, actionable steps, test plan).
Codebase: `/home/claude/gtm-stack` (read-only).

## Claims checked and confirmed

- `dq_checks.CheckResult` exists as a frozen dataclass `(name, passed, observed, threshold, detail)` (`packages/dq_checks/__init__.py:20-26`). The demo imports it as `import dq_checks as dq` (`scripts/demo.py:20`), so `dq.CheckResult` is the right spelling.
- `answer_key["duplicate_accounts"]` exists. Each entry is `f"{dup_id}>{orig_id}:{kind}"`, and the list is sorted (`packages/sample_data/__init__.py:87,160`). At 2,000 accounts there are 80 duplicates: 27 `spelling`, 27 `domain_alias`, 26 `subsidiary` (`j % 3` over 80). The originals carry 3 `source_ids` keys and the duplicates carry 1, so the survivor rule holds on this data.
- The audit step's "for the dedupe step to find later" line exists at `scripts/demo.py:81-82`.
- `pyproject.toml` has `[tool.pytest.ini_options] pythonpath`, `[tool.coverage.run] source` and `[tool.mypy] mypy_path = "packages:scripts"`. `Makefile:7` has `export PYTHONPATH := packages:scripts`.
- `builds/01_revenue_data/` does not exist yet. Only `builds/README.md` exists, and it already names `01_revenue_data`. A create is expected here, so this is not a finding.
- Hypothesis is pinned (`requirements.txt:206`, `hypothesis==6.170.17`) and already used in `tests/test_gtm_guard.py`. No new dependency is needed.
- `.gitignore` ignores `build/`, not `builds/`, so the new directory will be tracked.
- In the warehouse, `accounts.domain` is `TEXT NOT NULL` and `merged_into` is a nullable FK (`packages/warehouse/migrations/001_core.sql:9-20`). `warehouse.rows` returns plain dicts (`packages/warehouse/__init__.py:60-63`).

## Findings

### 1. Blocker: the plan describes a data flow that does not exist ("warehouse rows already loaded by the audit step")
Affected scope: plan, "Demo and wiring" bullet 1; `scripts/demo.py:62-86, 156-174`.
In `step_audit`, `tables` and `planted` (which holds the answer key) are local variables. The step closes the connection and returns only a `bool`. Each entry in `main`'s `steps` dict is an independent zero-argument lambda that returns `bool`, so nothing passes rows from audit to a later step. The implementer has to choose one of these:
- reopen `out/warehouse.db` and call `warehouse.rows(conn, "accounts")`, as `step_engine` does;
- change `step_audit`'s return type;
- regenerate the data.

The answer key has the same gap. It exists only in memory and in `out/csv/answer_key.json` (written by `sample_data.write_csv`, `packages/sample_data/__init__.py:180`). The plan does not say which source `dedupe` uses. Reading the JSON file and calling `sample_data.generate(args.accounts)` again give different answers when `warehouse.db` was built with a different `--accounts` value.

`--only dedupe` also has no rule for a missing `warehouse.db`. `main` auto-inserts `audit` only for `engine` (`scripts/demo.py:170-171`), and `tests/test_demo.py:24-28` tests that rule. The plan must say whether `dedupe` gets the same rule.

### 2. Major: "shows on the same scorecard" does not follow from returning a `CheckResult`
Affected scope: plan, the sentence after the Interface block; `scripts/demo.py:34-43, 74-76`.
The scorecard (`out/scorecard.html` and `out/scorecard.json`) is written only inside `step_audit`, from `dq_suite(tables)`, a fixed list of six checks. A `CheckResult` returned by a separate `dedupe` step never reaches those files. The plan must name the mechanism. One option is to add `score(...)` to `dq_suite`, but then `dq_suite` needs `answer_key` and the clean run needs a key (see finding 3). Another is a second `SuiteReport` written to its own file. As written, the claim is false for the current code.

### 3. Major: the clean run has no `duplicate_accounts` key
Affected scope: plan, "check clean data finds zero"; `packages/sample_data/__init__.py:160`.
With `plants=False`, `generate` returns `answer_key == {}`, not `{"duplicate_accounts": []}`. A step that runs `score(matches, ds.answer_key["duplicate_accounts"])` on clean data raises `KeyError`. The plan must say how the clean check is done: `.get("duplicate_accounts", [])`, an assertion that `find_duplicates(...)[0] == []`, or `score(..., [])`.

### 4. Major: the `score` signature fails mypy strict, and its `CheckResult` fields are not specified
Affected scope: Interface, `def score(matches, answer_key: Sequence[str])`; `pyproject.toml [tool.mypy] strict = true`.
`matches` has no type annotation, so `disallow_untyped_defs` fails under strict mode. It should be typed, for example `Sequence[Match]`. The plan also leaves every `CheckResult` field to the implementer: the `name` string (existing checks use `kind:column`, such as `null_rate:owner_id`), what `observed` and `threshold` hold (a count of mismatches, a precision value, or something else), and the `detail` text. Under the zero-decision rule these must be fixed, because they show on the scorecard and the demo prints them.

### 5. Major: `source_ids` is a JSON string, and the plan does not say how to parse it or what to do with bad JSON
Affected scope: Design "Survivor" rule, which the plan relies on but does not detail; `packages/sample_data/__init__.py:71,78`; `001_core.sql:17`.
`source_ids` is stored as `json.dumps({...})` text, both in the generator and in the warehouse (`TEXT NOT NULL`). "Most source systems" therefore means `len(json.loads(source_ids))`. The plan does not say this. It also does not say what happens when `source_ids` is not valid JSON or is not an object: raise, count as 0, or skip the row. This is an unhandled failure mode in a module that requires 100% branch coverage.

### 6. Major: the file boundary is incomplete and has no Create/Modify markers
Affected scope: the plan as a whole.
The plan lists `scripts/demo.py`, `pyproject.toml`, `Makefile` and `tests/test_dedupe.py`, without marking each one Create or Modify. The module itself, `builds/01_revenue_data/dedupe.py` (Create), is named only in the Design section, not in the plan. These files would also need changes and are not listed:
- `tests/test_demo.py` (Modify). `make test` enforces `--cov-fail-under=100` with branch coverage. The new step's failure branch (demo exits 1 when found differs from planted), the `--only dedupe` choice and any auto-audit rule are in `scripts/demo.py`, and only `test_demo.py` exercises `demo.main`. The plan's test list covers only `test_dedupe.py`.
- `scripts/demo.py` module docstring (lines 1-9). It numbers the demo steps 1-4, so it needs a dedupe step and should be updated in the same change.
- `README.md:33` describes what the demo proves, and `Makefile` has per-step targets (`audit`, `eval`). The plan should say whether `README.md` gets a line and whether `Makefile` gets a `dedupe` target and a `.PHONY` entry, or explicitly rule both out.

### 7. Major: the demo output format and the `merge_plan.json` schema are not specified
Affected scope: plan, "print found vs planted by kind ... write `out/merge_plan.json`".
Every existing demo line is asserted in `tests/test_demo.py` by its exact text (for example `"audit: planted problems found exactly: yes"`). The plan gives no exact text for the dedupe lines and no JSON shape for the merge plan. Missing are the top-level keys, whether each entry is a serialised `Match` (`dataclasses.asdict`), whether the skipped-row count is included, and the ordering. The implementer would be designing the output for a person to approve. The path should also be `args.out / "merge_plan.json"`, not a literal `out/`. The demo honours `--out`, and the tests use `tmp_path`.

### 8. Major: the Hypothesis property is false for dotless or blank domains unless the generator excludes them
Affected scope: plan, test bullet "renaming or `www.`-prefixing any account never changes which group it lands in".
By the Design's own rules, a dotless domain such as `acme` is skipped. Prefixing it gives `www.acme`, whose last two labels are `www.acme`, so the account becomes matchable. If two such accounts exist, they now form a group. The property only holds when the strategy draws domains that already have at least one dot. The plan must state the strategy: which domains, names and `merged_into` values it draws, and the example and deadline settings, given `make test` runtime. Otherwise the property either fails or gets weakened in an ad-hoc way.

### 9. Nit: the "mypy path" and lint invocation wording
Affected scope: plan, wiring bullet 2; `Makefile:21` (`mypy packages scripts`).
The key is `mypy_path`, a colon-separated string, so the change becomes `"packages:scripts:builds/01_revenue_data"`. `make lint` passes only `packages scripts` as targets. `dedupe.py` is still type-checked because `scripts/demo.py` imports it (follow-imports is normal by default). Even so, the plan should say whether to add `builds/01_revenue_data` to the `mypy` command line. Ruff (`ruff check .`) already covers it.

### 10. Nit: the `Sequence[Mapping[str, Any]]` input type and the `accounts` columns it relies on
Affected scope: Interface, `find_duplicates`.
The columns it reads are `account_id`, `domain`, `source_ids` and `merged_into`, and these match `ACCOUNT_SCHEMA` (`scripts/demo.py:28-31`). The plan should still list them, and say how a row with a missing `account_id` key is treated. The Design covers a missing `domain` but not a missing `account_id`.
