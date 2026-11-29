# Implementation Readiness Review: Build 1 duplicate detection, "## Implementation Plan"

Mode: REVIEW. Target: `detailed_range.md` lines 1-33 (spec `docs/designs/01-duplicate-detection.md` lines 72-104).
Standard: Implementation Readiness Standard (Zero-Decision Rule, Phasing, File Boundary, Actionable Steps, Test Plan).

Verdict: **Not ready.** The core algorithm (Design section) is mostly decided, but the plan leaves the merge
plan file format, the demo step's data source and answer-key source, the `CheckResult` field values, the
exact printed lines, the file allowlist and the test assertions to the implementer. One planned test (the
Hypothesis property) is false as written for inputs the Design says are legal.

Counts: 3 Blocker, 9 Major, 5 Nit.

---

## Blockers

### B1. `out/merge_plan.json` has no schema
- **Scope:** Plan "Demo and wiring", bullet 1 (lines 25-27); `scripts/demo.py`.
- **Finding & guidance:** The merge plan is the build's only deliverable ("The plan is the output",
  Done-means 3), yet its shape is never given. The implementer must choose: a bare list vs an object;
  `asdict(Match)` per entry vs adding fields (names, domains, kind); whether the skipped-row count and
  planted/found totals go in; key order and `indent`; sort order; whether `needs_review` rows are separate.
  A person will approve this file later, so its format is a contract. Specify it exactly, for example
  `{"matches": [asdict(m) for m in matches], "skipped_unusable_domain": <int>}` with `indent=2` and a
  trailing newline, matching `scorecard.json` style, written to `args.out / "merge_plan.json"` (not literal
  `out/`, since the demo's `--out` and the tests use `tmp_path`).

### B2. Where the dedupe step gets its rows and its answer key is undecided
- **Scope:** Plan "Demo and wiring", bullet 1 ("run on the warehouse rows already loaded by the audit
  step"); `scripts/demo.py` `step_audit`, `main`.
- **Finding & guidance:** In the current `demo.py`, each step is an independent lambda; `step_audit` keeps
  `tables` and `planted.answer_key` as locals and closes the connection, so nothing is "already loaded" for a
  later step. The implementer must decide between: (a) the dedupe step reopening `args.out / "warehouse.db"`
  and reading `warehouse.rows(conn, "accounts")` (as `step_engine` does), (b) returning tables from
  `step_audit`, or (c) calling dedupe inside `step_audit`. The answer key also has to come from somewhere:
  regenerating `sample_data.generate(n_accounts)` (deterministic) vs reading `out/csv/answer_key.json`.
  Option (a) with `--only dedupe` also needs the "insert audit first when `warehouse.db` is missing" rule that
  `main` has for `engine`, and a stale `warehouse.db` from a run with a different `--accounts` would make the
  regenerated key disagree. State the chosen data path, the answer-key source, and the extension of the
  `if "engine" in chosen ...` auto-audit rule to `dedupe`.

### B3. The Hypothesis property is false for inputs the Design allows, and targets an unexposed concept
- **Scope:** Plan "Tests" (lines 32-33); `tests/test_dedupe.py`; Interface block.
- **Finding & guidance:**
  1. "`www.`-prefixing any account never changes which group it lands in" fails for a dotless domain: `"foo"`
     is skipped as unusable, but `"www.foo"` has a dot and becomes the key `"www.foo"`, so the account moves
     from "skipped" into a group. It also fails for leading whitespace (`" foo.test"` normalizes to
     `"foo.test"`, but `"www. foo.test"` keeps the interior space and reduces to `" foo.test"`), and for an
     empty domain (`"www."` trims to `"www"`, still dotless, fine, but the rule must be stated). The test
     strategy must be defined (e.g. domains built from `[a-z0-9-]` labels, at least two labels, no
     surrounding whitespace) or the property restated to cover only usable, already-normalized domains.
  2. "Group" is not in the interface. `find_duplicates` returns only `(matches, skipped)`; a test can only
     infer grouping from `survivor_id`, and a `www.` prefix can change the *kind* of a match and, through
     ties, nothing else, but the property needs a precise observable. Either expose the key function
     (for example `match_key(domain: object) -> str | None`, returning `None` for unusable) and state the
     property against it, or state the property in terms of the returned matches (e.g. "the set of
     `{duplicate_id, survivor_id}` pairs is unchanged").
  3. "Renaming" is vacuous: `name` is never read by the algorithm. Keep it only if that is the intent (a
     regression guard against adding name matching), and say so.

---

## Majors

### M1. No explicit file allowlist
- **Scope:** Whole plan; Standard "Target Scope & File Boundary".
- **Finding & guidance:** The files are scattered across Design and Plan prose and some are missing. The plan
  should list exactly:
  - Create: `builds/01_revenue_data/dedupe.py`, `tests/test_dedupe.py`.
  - Modify: `scripts/demo.py`, `tests/test_demo.py` (not mentioned anywhere, but required: see M6),
    `pyproject.toml`, `Makefile`.
  - Decide and state: `README.md` (the "What is here" table and the `scripts/demo.py` row describe the demo's
    steps) and `builds/README.md`; `.github/workflows/ci.yml` unchanged (it calls `make lint` and
    `make demo`, so no edit is needed, which should be said).
  - Confirm no `__init__.py` in `builds/01_revenue_data/` (the directory name starts with a digit, so it can
    only be used as a path entry, and the module is imported as top-level `dedupe`; say so).

### M2. `score` is under-specified and will not pass `mypy --strict`
- **Scope:** Interface, `score` (line 16); `builds/01_revenue_data/dedupe.py`.
- **Finding & guidance:**
  - `matches` has no annotation; strict mode rejects it. Give `matches: Sequence[Match]`.
  - The four other `CheckResult` fields are undecided: `name` (e.g. `"duplicates"` or
    `"dedupe:duplicate_accounts"`), `observed` and `threshold` (count found vs planted? precision? recall?
    count of mismatches with threshold 0, like `referential`?), and the `detail` text. Done-means 1 talks
    about precision and recall, but `CheckResult` holds one number. Pick one, e.g.
    `CheckResult("dedupe", found == planted, len(found ^ planted), 0, f"{len(found)} found, {len(planted)} planted, {len(found - planted)} extra, {len(planted - found)} missed")`.
  - The conversion from `Match` to the answer-key string is not written down. State it:
    `f"{m.duplicate_id}>{m.survivor_id}:{m.kind}"`.
  - "Exact comparison" must say set vs sorted-list equality (duplicates in `matches` would pass a set
    comparison but fail a list comparison).
  - Empty case: both empty (clean data) — does `score([], [])` pass? `SuiteReport` treats empty as failing,
    so say explicitly that `score` passes on `[] == []`.

### M3. `find_duplicates` edge-case rules are not decided
- **Scope:** Interface, `find_duplicates` (line 13); Design "Match key", "Skipped rows", "Survivor", "Bad input".
- **Finding & guidance:** Decisions the implementer would have to make:
  - **Order of normalization vs the dotless test:** `"foo."` trims to `"foo"` — skipped? `"."` or `".test"`
    or `"foo..test"` (empty labels) — skipped or keyed? Write the exact sequence, e.g.
    `d = str(domain).strip().lower().rstrip("."); if "." not in d or "" in d.split("."): skip`.
  - **Non-string domain** (`None` from a missing key, or an int): skip, raise, or `str()`? The spec says
    "empty or missing"; state that `None` and missing count as unusable.
  - **"`merged_into` set":** is `""` set? Warehouse returns `None` for SQL NULL. State `merged_into not in (None, "")`.
  - **Does a merged row with a bad domain count in `skipped`?** The docstring says the count is "rows skipped
    for an unusable domain". State that merged rows are excluded first and never counted.
  - **`source_ids` parsing:** it is a JSON string in the data (`json.dumps(...)` in `sample_data`, `TEXT` in
    the warehouse). State `len(json.loads(row["source_ids"]))`, and what happens on invalid JSON, a missing
    key, or a non-object (treat as 0 systems? raise?). This is a trust boundary per Ponytail.
  - **Kind comparison "same host":** raw domain string or normalized host? (`"Foo.test"` vs `"foo.test"` —
    spelling, presumably on normalized hosts.) And is the `www.` rule symmetric (survivor has `www.`,
    duplicate does not)? State both.
  - **Tie-break** "lowest `account_id`" is plain string comparison; say so (`"acc-d0001" < "acc-00001"` is
    false since `'d' > '0'`, which is what the data needs, but it should be stated, not discovered).

### M4. Demo output lines and pass condition are not specified
- **Scope:** Plan "Demo and wiring", bullet 1; `scripts/demo.py`; `tests/test_demo.py`.
- **Finding & guidance:** "print found vs planted by kind" leaves the wording, which tests then must assert.
  Give the exact lines, e.g. `dedupe: found 80 of 80 planted (spelling 27/27, domain_alias 27/27,
  subsidiary 26/26), 26 need review, 0 skipped`, `dedupe: planted duplicates found exactly: yes`,
  `dedupe: clean data finds zero: yes`, `dedupe: merge plan written to merge_plan.json`. State the step's
  return value exactly: `score(...).passed and clean_found == 0` — and whether a non-zero skipped count on
  planted or clean data fails the step (sample data has none, so it should, as a tripwire).

### M5. The audit-line removal is ambiguous
- **Scope:** Plan bullet 1, last sentence; `scripts/demo.py` lines 420-421 (current file).
- **Finding & guidance:** "The audit step's 'for the dedupe step to find later' line goes" can mean delete the
  whole `say(f"  planted duplicate accounts ...")` call, or only the parenthetical. Say which. Also update the
  module docstring step list (currently four numbered steps) and where `dedupe` sits in the order
  (after `audit`, before `engine` is the natural choice; state it, since `steps` dict order is run order).

### M6. `tests/test_demo.py` changes and 100% coverage of the new demo code are not planned
- **Scope:** Plan "Tests"; `tests/test_demo.py`; Done-means 4.
- **Finding & guidance:** `make test` enforces `--cov-fail-under=100` with branch coverage over `scripts`.
  The new `step_dedupe` has at least a pass and a fail branch, plus the new `--only dedupe` auto-audit
  branch. Nothing in the plan tests them. Add to the plan: in `test_demo.py`, assert the new dedupe lines in
  `test_full_demo_gives_the_expected_answers` and that `merge_plan.json` exists; a test of `--only dedupe` on
  an empty `tmp_path` (audit inserted first); and a failure test (monkeypatch the answer key or
  `dedupe.find_duplicates`) asserting exit 1 and `"demo: FAILED: dedupe"`. Note the existing `wrong_key`
  monkeypatch in `test_demo_fails_when_planted_problems_are_missed` takes `(n, plants=True)`; if the dedupe
  step calls `generate` with other keywords it breaks that test.

### M7. Test plan names topics, not cases with expected results
- **Scope:** Plan "Tests" (lines 30-33); `tests/test_dedupe.py`.
- **Finding & guidance:** Each item needs inputs and the expected assertion, for example:
  - Group of three (original + spelling + subsidiary): two `Match`es, both `survivor_id` = original, kinds
    `spelling` and `subsidiary`, actions `safe` and `needs_review`.
  - Tie (equal `source_ids` counts): survivor is the lowest `account_id`.
  - Already-merged row sharing a domain: no match, not counted in `skipped`.
  - Blank (`""`, `"  "`, `None`, missing key) and dotless (`"localhost"`, `"foo."`) domains: no matches, and
    `skipped` equals the number of such rows; two blank rows are not matched to each other.
  - Case and trailing dot: `"Foo.Test."` and `"foo.test"` match as `spelling`.
  - `www.` on the survivor side, and `eu.www.` / deeper subdomains: expected kind.
  - Wrong answer key: one removed entry and one extra entry each make `score(...).passed` false, with the
    expected `observed`.
  - Output sorted by `duplicate_id`.
  - Answer-key test: `sample_data.generate(2000)`; `score(find_duplicates(accounts)[0], key["duplicate_accounts"]).passed`
    and `skipped == 0`; clean: `find_duplicates(generate(2000, plants=False).tables["accounts"]) == ([], 0)`.

### M8. No phases or checkpoints
- **Scope:** Whole plan; Standard "Phasing & Checkpoints".
- **Finding & guidance:** Partition, e.g. Phase 1: `pyproject.toml` + `Makefile` path wiring, `dedupe.py`,
  `tests/test_dedupe.py` (`make test` green at 100%). Phase 2: `demo.py` step, `test_demo.py` updates, README
  (`make test` and `make demo` green). State the checkpoint command per phase.

### M9. Path wiring is named, not written
- **Scope:** Plan bullet 2 (lines 28-29); `pyproject.toml`, `Makefile`.
- **Finding & guidance:** Give the exact new values: `pythonpath = ["packages", "scripts", "tests",
  "builds/01_revenue_data"]`, `source = ["packages", "scripts", "builds/01_revenue_data"]`,
  `mypy_path = "packages:scripts:builds/01_revenue_data"`, `export PYTHONPATH :=
  packages:scripts:builds/01_revenue_data`. Also decide whether the `lint` target's
  `$(PY) -m mypy packages scripts` gains `builds/01_revenue_data`. Without it, `dedupe.py` is checked only
  because `demo.py` imports it; passing the directory explicitly with `explicit_package_bases` should map it
  to module `dedupe` via `mypy_path`, but the plan should pick one and say so. CI calls `make lint` and plain
  `python -m pytest` (which reads `pyproject.toml`), so the `Makefile` `PYTHONPATH` only matters for
  `make demo`; confirm `scripts/demo.py` run as a script finds `dedupe` that way.

---

## Nits

### N1. Scorecard placement is unclear
- **Scope:** Plan line 20 ("shows on the same scorecard"); `scripts/demo.py` `step_audit`.
- **Finding & guidance:** The scorecard files are written by `step_audit` from `dq_suite`. Does the dedupe
  `CheckResult` get added to `scorecard.html`/`scorecard.json` (and if so, by which step, given B2), or does
  "same scorecard" only mean "same type"? If it is added to `dq_suite`, `report.passed` and
  `found_vs_planted` in the audit step change meaning. State which.

### N2. `kind` and `action` as bare `str`
- **Scope:** Interface `Match`.
- **Finding & guidance:** `Literal["spelling", "domain_alias", "subsidiary"]` and
  `Literal["safe", "needs_review"]` cost nothing and let mypy strict catch typos. Decide; either is fine if stated.

### N3. Imports inside `dedupe.py`
- **Scope:** Interface; Design "standard library only".
- **Finding & guidance:** `dq.CheckResult` implies `import dq_checks as dq`, a house package, not stdlib.
  Say "standard library plus `dq_checks`", and list the imports (`json`, `dataclasses`, `collections.abc`,
  `typing`).

### N4. `--only` choices update
- **Scope:** `scripts/demo.py` `main`.
- **Finding & guidance:** State `choices=("audit", "dedupe", "engine", "guard", "eval")` and the new `steps`
  entry, so the order is fixed.

### N5. Subsidiary flag source of truth
- **Scope:** Interface `Match.action`.
- **Finding & guidance:** State the rule as code-level: `action = "needs_review" if kind == "subsidiary" else "safe"`,
  and that the merge plan does not itself call `gtm_guard` (Done-means 3 says merges are `ASK`, but nothing
  here touches the guard; say so to prevent an opportunistic wiring).

---

## What is ready
- Algorithm intent (last-two-labels key, survivor by most source systems then lowest id, kind rules,
  subsidiary review flag, skipping merged and bad-domain rows) is decided in Design and implementable once
  M3's edge rules are written down.
- No new dependency: `hypothesis` is already pinned in `requirements.txt` and used in `tests/test_gtm_guard.py`.
- `ruff check .` already covers `builds/`; CI needs no change.
