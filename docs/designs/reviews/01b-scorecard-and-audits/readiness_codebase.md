# Readiness review: codebase details (01b-scorecard-and-audits.md)

Reviewer: EGM Codebase Details Goldfish, Mode REVIEW. Standard: implementation-readiness-standard.md.
Scope: lines 206-238 (Implementation Plan), plus every code reference in Design (lines 84-204).
Method: read `scripts/demo.py`, `builds/01_revenue_data/dedupe.py`, `builds/02_signal_outbound/outbound.py`,
`packages/{dq_checks,gtm_guard,warehouse,sample_data,eval_harness}`, `Makefile`, `.github/workflows/ci.yml`,
`tests/test_demo.py`, `tests/test_dedupe.py`, `tests/test_dq_checks.py`. Ran the sample data and dedupe at
2,000, 200 and 100 accounts, and ran `scripts/demo.py --only audit` with an empty stub `gtm` package.

## What was checked and holds

- Every number in the metric table (lines 47-50) and in the tests (lines 225-228) reproduces: 2,080 rows,
  2,020 complete, 60 missing `owner_id` (the only missing field), 80 matches, 54 safe, 2,026 live after the
  safe merges, 1,966 complete, 26 left, and those 26 are exactly the planted `:subsidiary` keys. Clean data:
  100% and 0 matches. No planted row has `merged_into` set and `find_duplicates` reports 0 unusable.
- `make audit` (`scripts/demo.py --out out --only audit`) exits 0 on the real key and 1 when the answer key is
  wrong (tested by removing one `missing_owner` id). `step_audit` already returns False when a planted
  problem is missed or clean data fails, and `main` maps that to exit 1 (`scripts/demo.py:91`, `:257`).
- Lazy import claim (lines 148-150): every module `scripts/demo.py` imports, other than
  `warehouse.engine_link`, imports only the standard library (`python3 -S` with the repo PYTHONPATH loads
  `dedupe, dq_checks, eval_harness, gtm_guard, outbound, sample_data, warehouse` and no third-party
  module). `warehouse/__init__.py` does not import `engine_link`. The only `gtm` import on this path is
  `packages/warehouse/engine_link.py:14`. ruff's selected rules (E,F,W,I,B,UP,SIM,RUF) do not include
  PLC0415, so an import inside `step_engine` does not fail lint.
- `gtm_guard` API used in section 5 exists as described: `Policy(reads, writes)`, `Action(system,
  operation, method, target, payload_keys)`, `guarded(policy, *, audit, approve=None)`, `GuardRefused`,
  `ListAudit.records`, rule `GG6` for a declared write, a broken approver audited as a deny. The `sync`,
  `MockCRM`, `Synced` shape mirrors `builds/02_signal_outbound/outbound.py:80-314` exactly.
- Action SHAs: `ci.yml` pins `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1` and
  `actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0`; the version comments at lines
  135 and 138 match. (Tags could not be resolved against github.com from this session.)
- `ci.yml` has `permissions: contents: read`; the audit job adds no Action that CI does not already use.

## Findings

### 1. Blocker: the lazy import breaks an existing test, and the plan does not say how to fix it
Affected: lines 149-150, 204, 217; `tests/test_demo.py:59-66`.
`test_demo_fails_when_the_engine_files_are_refused` does `monkeypatch.setattr(demo.engine_link,
"read_engine", refuse)` and `raise demo.engine_link.EngineLinkError(...)`. Once the top-level
`from warehouse import engine_link` is removed from `scripts/demo.py:32`, `demo.engine_link` does not exist
and the test errors with AttributeError. The risk row at line 204 says "its refusal test still run[s] in CI";
unchanged, it does not. The plan lists `tests/test_demo.py` but names no change to this test. State the fix:
patch `warehouse.engine_link.read_engine` (for example `monkeypatch.setattr("warehouse.engine_link.read_engine",
refuse)`) and import `EngineLinkError` from `warehouse.engine_link` in the test.

### 2. Major: "paused after 60 days with no repo activity" does not apply to this repo
Affected: lines 151-152, 202, 182 (README).
GitHub disables scheduled workflows after 60 days without activity in public repositories only. The remote
`dontaxbernard/gtm-stack` is private (`gh api` reports `"private": true`). The README and risk table would
state a limit this repo does not have. Either drop the claim or write it as "if the repo is made public".

### 3. Major: the failure email does not go to "the repo owner"
Affected: line 64 (Goal 3), line 151.
For a `schedule` run, GitHub sends the failure notification to the user who last changed the cron line in
the workflow file, and only if that user's Actions notification settings include email for failed runs. For
a `workflow_dispatch` run it goes to the user who started it. Say this precisely in the spec and README
(and that the owner must be the one who commits the cron line, or check their notification settings).

### 4. Major: the answer-key comparisons in `found_vs_planted` are not specified
Affected: lines 60-62, 113-114; `scripts/demo.py:53-66`.
The current comparisons derive a count from `observed` and `len(tables["accounts"])`. For the three new
rows the plan leaves the formula to the implementer:
- completeness: incomplete = `round((1 - observed) * live)`, where `live` excludes merged rows; the
  function today has no live count.
- duplicates after safe merges: the denominator is the live count after merges (2,026), which
  `found_vs_planted` cannot know without calling `dedupe.after_safe_merges` itself.
- "planted `subsidiary` entries": the key holds strings `dup>survivor:kind`; the filter
  (`k.endswith(":subsidiary")`) and the comparison (count, not set) are unstated.
Write the three expressions, or have `found_vs_planted` recompute counts directly from `tables` and `dedupe`
instead of back-computing from rates.

### 5. Major: at the test size (200 accounts) the "after" row passes on planted data
Affected: lines 50-52, 113, 233; `tests/test_demo.py:10-13` runs with `--accounts 200`.
At 200 accounts the after-merge rate is 2 of 202 = 0.99%, which meets `max 0.01`, so that row prints
`pass`, not `FAIL (planted, expected)`. At 100 accounts it is 1 of 101, also a pass. Line 52 ("both miss
their targets on the planted data") holds only at 2,000. The plan should give the 200-account values the
demo test asserts (completeness 202 of 208, duplicates 8 of 208, after 2 of 202, pass) so the implementer
does not have to discover them, and should not label that line as an expected failure.

### 6. Major: the step summary will say "Checks failed" on every green run
Affected: lines 116-118, 143-145, 150-151.
`SuiteReport.passed` is False whenever a planted problem is found, which is the expected state, so
`to_markdown()`'s verdict line ("Checks failed", same as `to_html()`) appears on every successful daily run,
and the red/green meaning lives only in `found_vs_planted`, which is not written to `scorecard.md`. A reader
of the summary page cannot tell a healthy run from a broken one. Specify a line in `scorecard.md` (or in the
summary step) that states the audit verdict: "planted problems found exactly: yes/no; clean data passes:
yes/no".

### 7. Major: how the "`--only audit` with `gtm` unimportable" test works is not specified
Affected: lines 234-235.
CI installs the engine, and `demo` is already imported at the top of `tests/test_demo.py`, so setting
`sys.modules["gtm"] = None` after import proves nothing about module-level imports. The test needs either
`importlib.reload(demo)` after blocking `gtm` and evicting `warehouse.engine_link` from `sys.modules`, or a
subprocess. Choose one. Also state what `step_engine` does when the import itself fails
(`ModuleNotFoundError` is not an `EngineLinkError`, so today it would crash with a traceback, not print
`engine: refused`).

### 8. Major: file list is not marked Create/Modify throughout
Affected: lines 210-218.
Two entries say "new"; the rest are implied modifications. Mark each entry Create or Modify. The list also
omits files whose text becomes wrong: `README.md` (says `make audit` is "data-quality suite only", the
scorecard is HTML only, and `dq_checks` makes "a suite report (JSON + HTML)") and the `scripts/demo.py`
docstring (step 1 and 5). Either add them or state they stay as they are.

### 9. Major: `duplicate_rate` and `after_safe_merges` are missing types and result fields
Affected: lines 101-108.
Under mypy strict, `accounts` needs a type (`Sequence[Mapping[str, Any]]`, matching `find_duplicates`).
The plan gives no `detail` text for `duplicate_rate` (completeness gets one at line 94) and no `observed`
value for the failure cases of either new check. For comparison, `null_rate` fails with observed 1.0 and
`schema_valid_rate` with 0.0; "like `null_rate`" (line 96) would give a min-rate check observed 1.0, which
reads as complete. Name the values (suggest 0.0 for `completeness`, 1.0 for `duplicate_rate`). Also note
that `dq_suite` must call `find_duplicates` again to get the `Result` for `after_safe_merges`, because
`duplicate_rate` does not return it; say whether that is acceptable or whether `duplicate_rate` takes a
`Result`.

### 10. Nit: Markdown escaping is under-specified
Affected: lines 117-118, 224.
Say what `|` and a newline become (`\|` and `<br>` or a space), whether `name` is escaped as well as
`detail`, the heading level, and how `observed`/`threshold` are formatted (`to_html` uses `:g`, so
completeness shows `0.971154`, not `97.1%` as in the metric table).

### 11. Nit: the summary step fails noisily if the audit crashes before writing
Affected: lines 143-145.
`if: always()` also runs after cancellation, and `cat out/scorecard.md` fails if the file was never written.
Use `if: ${{ !cancelled() && hashFiles('out/scorecard.md') != '' }}` or `cat ... || true`.

### 12. Nit: top-of-the-hour cron
Affected: line 126.
GitHub documents that schedules can be delayed or dropped under load, most often at the start of the hour.
An off minute (for example `17 14 * * *`) is the usual choice. The comment "06:00 Pacific (standard time)" is
correct (14:00 UTC; 07:00 during daylight time).

### 13. Nit: completeness "after the safe merges" is in the metric table but no check computes it
Affected: line 49 vs. lines 58-59, 112-113.
The table shows 97.0% after merges; the suite adds only `duplicate_rate:after_safe_merges`. Either add the
row or mark the table cell as README-only (and say how it is computed).

### 14. Nit: references the implementer cannot resolve in the repo
Affected: lines 39, 69, 181-184, 229.
"The plan's README contract" is not in this repo; say the list in section 6 is the complete contract or link
it. Line 229 says "an approver"; the parameter is `approve` (`packages/gtm_guard/__init__.py:122`).
Lines 135 and 138 use `<same SHA as ci.yml>`; write the literal SHAs to remove a copy step.

### 15. Nit: `Synced` duplicated across builds
Affected: lines 164-165; `builds/02_signal_outbound/outbound.py:80-82`.
A second identical dataclass. Acceptable if builds must not import each other; say so, or move it to
`gtm_guard`.

### 16. Nit: `merge_plan` signature change touches an existing test
Affected: line 212; `tests/test_dedupe.py:81`, `scripts/demo.py:168`.
`merge_plan(result)` is called with one argument today. State whether `synced` is required (then update
`tests/test_dedupe.py:81`) and that `step_dedupe` must call `sync` before writing `merge_plan.json`.
