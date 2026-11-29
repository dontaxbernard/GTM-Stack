# Implementation readiness review: 01b-scorecard-and-audits.md

Reviewer: Implementation Readiness Goldfish (EGM, Mode: REVIEW)
Target: `docs/designs/01b-scorecard-and-audits.md`, lines 206-238 (Implementation Plan), read with Design (lines 84-184).
Standard: implementation-readiness-standard.md (zero-decision rule, phasing, file boundary, actionable steps, test plan).

Verdict: not ready. No blockers. Six majors leave choices to the implementer that tests will then pin down. All of
them can be fixed in the text with a few lines each.

Checked against the code and found sound: the stdlib-only claim for the audit job (`dq_checks`, `sample_data`,
`warehouse`, `eval_harness`, `gtm_guard`, `outbound` and `dedupe` import only the standard library and repo
packages; only `warehouse/engine_link.py` imports `gtm`). The metric numbers (80 planted = 27/27/26 by `j % 3`, so
54 safe and 26 subsidiary; missing owners are sampled after duplicates are copied, so 60 stay incomplete after the
merges). Line 135's "same SHA as ci.yml" resolves to `ci.yml` lines 24 and 33.

## Findings

### M1. Major: the lazy `engine_link` import breaks an existing test, and the plan does not say how to fix it
- Scope: line 213 ("lazy `engine_link` import"), line 217 (`tests/test_demo.py`), Design line 149, Risk line 204.
- Finding: `tests/test_demo.py:59-66` (`test_demo_fails_when_the_engine_files_are_refused`) does
  `monkeypatch.setattr(demo.engine_link, "read_engine", refuse)` and raises `demo.engine_link.EngineLinkError`.
  Once the import moves inside `step_engine`, `demo` no longer has an `engine_link` attribute, so this test fails
  with `AttributeError`. Risk line 204 says this refusal test "still runs", but it cannot run unchanged.
- Guidance: name the change. For example, in `step_engine` use `from warehouse import engine_link`, and in the
  test import `from warehouse import engine_link` and patch `engine_link.read_engine` (the module object is the
  same one, so the patch still takes effect).

### M2. Major: how the three answer-key comparisons get their counts is not stated
- Scope: Design line 113-114, Goal 2 (line 60-62), Tests line 233.
- Finding: `found_vs_planted` compares counts. The new rows only expose rates (`observed` = rate). The current
  pattern recovers a count with `round(observed * len(tables["accounts"]))` (demo.py:59). For the new rows that
  denominator is wrong. Completeness and `duplicate_rate` are measured on live accounts, and the after row is
  measured on live accounts minus the safe matches. The plan also does not say whether "incomplete accounts equal
  `missing_owner`" is a count check or a set check, or how the planted `subsidiary` count is found
  (`k.endswith(":subsidiary")` over `duplicate_accounts`).
- Guidance: give the three expected entries exactly, for example:
  - `"completeness": (round((1 - obs) * live), len(key["missing_owner"]))`
  - `"duplicate_rate": (round(obs * live), len(key["duplicate_accounts"]))`
  - `"duplicate_rate:after_safe_merges": (round(obs * live_after), sum(k.endswith(":subsidiary") for k in key["duplicate_accounts"]))`

  Define `live` and `live_after`. A simpler option: put the count in the result (for example `observed` = count
  and `threshold` = max count). That choice also has to be written down, because it changes what the scorecard
  shows.

### M3. Major: `dq_suite` has to produce a dedupe `Result` for the after row, and where that happens is not stated
- Scope: line 108, line 112-113, line 213.
- Finding: the after row is `duplicate_rate(after_safe_merges(accounts, result), ...)`, so `dq_suite` needs a
  `Result`. `dq_suite(tables)` takes only tables and is also called on clean data (demo.py:88) and in
  `test_found_vs_planted_reports_mismatches`. The plan does not say whether `dq_suite` calls
  `dedupe.find_duplicates` itself or takes the result as a parameter. It also does not say how "live accounts" are
  filtered for `completeness` (`not row.get("merged_into")`, matching `find_duplicates`).
- Guidance: state that `dq_suite` computes `live = [a for a in accounts if not a.get("merged_into")]` and
  `result = dedupe.find_duplicates(accounts)` inside itself. Keep its signature unchanged so the existing callers
  and tests still work.

### M4. Major: the result fields and detail text for the new checks are only partly specified
- Scope: Design lines 94-96 and 105-108, Tests lines 222-226.
- Finding: the plan leaves these choices open:
  - `completeness`: the pass rule (`rate >= min_rate`?), the `observed` value on empty input (`null_rate` uses
    1.0, `schema_valid_rate` uses 0.0), and whether the detail lists all column names (line 94 writes "...").
  - `duplicate_rate`: `observed`, `threshold` and pass rule; the detail string (not given at all); the `observed`
    value for "no live accounts"; and whether the denominator counts `unusable` rows (live by the definition on
    line 15, but never matched).
  - The parameter types of `duplicate_rate(accounts, ...)` and `after_safe_merges(accounts, ...)`. mypy strict
    requires them; presumably `Sequence[Mapping[str, Any]]`.

  Tests and the demo's printed lines (demo.py:86-87 prints `r.detail`) will lock in whatever the implementer picks.
- Guidance: give each a full `CheckResult(...)` expression, including the detail f-string, for example
  `f"{dups} of {live} live accounts are duplicates"`. State that `unusable` rows stay in the denominator.

### M5. Major: the `to_markdown` format is not exact
- Scope: Design lines 116-118, Tests line 224, Risk line 201.
- Finding: the plan does not give:
  - the heading level and text;
  - the verdict wording (the same strings as `to_html`?);
  - the column headers;
  - the number format (`:g` as in `to_html`?);
  - how the pass/FAIL cell is written;
  - what a newline becomes (`<br>`, a space, or `\n` removed);
  - how `|` is escaped (`\|`), and whether the backslash itself and `name` are escaped too;
  - whether there is a trailing newline. This matters, because `$GITHUB_STEP_SUMMARY` is appended to.

  The escaping test cannot be written without these.
- Guidance: give a short worked example: one result in, the exact Markdown text out. Also give the escape rule,
  for example `s.replace("\\", "\\\\").replace("|", "\\|").replace("\r", "").replace("\n", "<br>")`, applied to
  `name` and `detail`.

### M6. Major: no phases or checkpoints
- Scope: lines 206-238 as a whole.
- Finding: the standard requires the work to be split into phases, each of which builds and tests. The plan has a
  file list and a test list, but no order. There is a real dependency to manage:
  - `merge_plan(result)` becomes `merge_plan(result, synced)`, which breaks `tests/test_dedupe.py:81` and the call
    in `demo.py:168` until both change.
  - The lazy import (M1) must land before `audit.yml` can pass.
- Guidance: list phases, each ending green on `make test` and `make demo`. For example:
  1. `dq_checks.completeness` and `to_markdown`, with tests.
  2. `dedupe.duplicate_rate` and `after_safe_merges`, with tests.
  3. Guarded merges: `POLICY`, `MockCRM`, `Synced`, `sync`, and the `merge_plan` signature, with its test and the
     `demo.py` call site.
  4. `demo.py`: suite rows, comparisons, `scorecard.md`, lazy import, and the dedupe-step proof, with
     `test_demo.py`.
  5. `audit.yml` and `test_audit_workflow.py`.
  6. The READMEs.

### M7. Major: the new demo output lines are not written out
- Scope: line 175-177, Tests line 233 ("the full run prints the new lines").
- Finding: `test_demo.py` asserts exact strings (lines 19-34). The plan gives no text for:
  - the dedupe step's CRM sync line;
  - the scorecard.md mention;
  - what the dedupe step prints when the merge proof fails.

  It also does not list the keys of the dedupe proof (written 0, refused == safe, `not crm.records`, audit count
  == safe, all deny/GG6). Outbound uses an `ok` dict (outbound demo lines 204-216). The plan does not say whether
  dedupe should copy that pattern or extend the existing `return check.passed and not clean.matches`.
- Guidance: give the exact line, for example
  `f"dedupe: CRM merges without a person's yes: {synced.written} written, {synced.refused} refused and audited: {yes}"`.
  State that step_dedupe returns `check.passed and not clean.matches and crm_ok`. Also give the expected values at
  `--accounts 200`: 6 safe, so `0 written, 6 refused`.

### N1. Nit: how the "`gtm` unimportable" test works is not stated
- Scope: Tests line 234-235.
- Finding: `warehouse.engine_link` (and `gtm`) may already be in `sys.modules` from other tests, such as
  `test_warehouse.py:9-10`. So "`gtm` unimportable" needs a chosen mechanism. Options: run a subprocess with a
  `PYTHONPATH` that hides `gtm`, or `monkeypatch.setitem(sys.modules, "gtm", None)` plus deleting
  `warehouse.engine_link` from `sys.modules`.
- Guidance: name one. The `sys.modules` approach stays in-process and counts toward coverage.

### N2. Nit: the `MockCRM.merge_accounts` body and the shortcut comments are not given
- Scope: lines 161-162, header line 3-5, Risk line 200.
- Finding:
  - The plan says only "records what would be written". Outbound's `MockCRM` appends `dict(body)` to
    `self.records`, returns `True`, and carries a `shortcut:` comment about idempotency.
  - The plan does not list where the required `shortcut:` comments go, or their text: the sample-data-only audit
    (in the workflow and in which code file), no retry or idempotency on `sync`, and the merges marked done in a
    copy only.
- Guidance: say "same as `outbound.MockCRM.enroll_sequence`". List each `shortcut:` comment with its file and
  text.

### N3. Nit: whether `merge_plan`'s `synced` is required or optional
- Scope: line 173, line 212.
- Finding: `merge_plan(result, synced)` implies `synced` is required. The plan should say so, and give the key's
  form: `"crm_sync": asdict(synced)`, as in `outbound.plan`, which yields `{"written": n, "refused": n}`. It should
  also say to update `tests/test_dedupe.py:79-85` to the new expected dict.

### N4. Nit: the summary step's behaviour when the scorecard is missing
- Scope: Design line 143-145.
- Finding: with `if: always()`, if `make audit` fails before `out/scorecard.md` exists (an import error, for
  example), `cat` fails as well. The run is red either way, but the summary is empty and gives no hint why.
- Guidance: state whether to accept this, or use `[ -f out/scorecard.md ] && cat ... || echo "no scorecard written" >> "$GITHUB_STEP_SUMMARY"`.

### N5. Nit: the `builds/README.md` link text and the README's "what was learned" section
- Scope: line 216, Design line 181-184.
- Finding: the link text is not given. Copy item 2's pattern: append "See [its README](01_revenue_data/README.md)"
  to item 1. "What was learned" has no content listed, so the implementer has to write findings themselves.
- Guidance: give the link line, and two or three bullet points for "what was learned".

### N6. Nit: the way the workflow test checks "no other permission" is not given
- Scope: Tests line 236-238.
- Finding: the test is said to read the file "as text", but checking that `contents: read` is the only permission
  is easier and more reliable with `yaml.safe_load`. PyYAML is already in `requirements.txt`. One catch:
  `safe_load` reads the key `on` as `True`.
- Guidance: say text or YAML. If YAML, note the `on`/`True` catch.
