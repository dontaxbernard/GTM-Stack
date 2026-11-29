# Zoom-out review, part 1: 01b-scorecard-and-audits.md

Reviewer: Skeptical Architect (Zoom Out Goldfish), Mode: REVIEW.
Target: `docs/designs/01b-scorecard-and-audits.md` (draft 1, 238 lines).
Baseline read: `01-duplicate-detection.md`, `dedupe.py`, `dq_checks/__init__.py`, `scripts/demo.py`,
`ci.yml`, `Makefile`, `gtm_guard/__init__.py`, `outbound.py`, Build 2 README, `tests/test_demo.py`, owner's
plan `deepseek_markdown_20261129_b880ac.md` sections 3-12, and `deepseek_markdown_20261129_472529.md` line 177.

## Context sufficiency (prerequisite)

Passes. The objective (finish Build 1: metric-led scorecard, scheduled audit, guarded merges, README) and
the reason (trust in the CRM) are clear from lines 7-11 and 25-39.

## Summary

| # | Severity | Scope | One line |
| --- | --- | --- | --- |
| 1 | Major | Problem item 2 (35-36), Goal 3 (63-64), Design 4 (120-152), Non-goals (77-78) | The stated problem is already solved by CI; the daily job re-runs a deterministic self-test. Keep it (the plan asks for it) but state what it is. |
| 2 | Major | Design 2 (98-108), metric table (47-50), Tests (227-228) | `after_safe_merges` simulates merges to compute a number `Result` already holds. |
| 3 | Major | Goal 2 (60-61), Design 3 (112-114) | Duplicates are found and checked against the answer key twice: in the audit step and in the dedupe step. |
| 4 | Nit | Design 5 (154-177) | Second copy of Build 2's `MockCRM`/`Synced`/`sync`; fine, but name it; URL and quoting detail is below design altitude. |
| 5 | Nit | Design 1 (86-96) | Speculative reason for placement; a second definition of "empty" next to `null_rate`. |
| 6 | Nit | Metric table (47-50) | "After" completeness has no goal, suite row or test. |
| 7 | Nit | Line 43 | The metric source is a different plan file from the one cited as context. |
| 8 | Nit | Design 4 (148-150), Tests (233-235) | The lazy import breaks how `tests/test_demo.py` patches `demo.engine_link`; the test plan should say so. |
| 9 | Nit | Goal 4 (65), Design 4 | Cite the owner's approval for the new workflow. |

No Blockers.

## Findings

### 1. Major: the scheduled audit's stated problem is already solved, and the job is a self-test, not an audit

Scope: Problem item 2 (lines 35-36), Goal 3 (lines 63-64), Design 4 (lines 120-152), Non-goals (lines 77-78),
Risks row 1 (line 200).

Line 35-36 says "A check that silently stops working goes unnoticed until someone runs `make demo` by hand."
That is not true today. `ci.yml` lines 48-49 run `make demo` on every push to `main` and `build/**` and on
every pull request, and `make demo` includes the audit step. The sample data is seeded and `sample_data.AS_OF`
is fixed, so `step_audit` gives the same answer on every run of the same commit. A check can only "break"
through a commit, and CI already runs on every commit. Between commits, the daily run can only catch drift in
the runner image or the Python 3.13 patch version.

The job also does not audit anything in the usual sense. `step_audit` returns success when the planted suite
fails and the clean suite passes (`demo.py` line 91: `not misses and not report.passed and clean.passed`).
That is a test of the checks, not an audit of data. When a real source arrives (line 78 says Build 3), the
pass rule has to change: on real data a failing suite is the alert, not the expected result. So the
scheduled entry point is the demo's self-test, and a second entry point will be needed later. The doc admits
part of this at lines 77-78 but frames the problem as if the schedule fixes something.

Why it matters for simplicity: the lazy-import change (lines 148-150), the new workflow file, a new test file
(`tests/test_audit_workflow.py`, lines 217-218 and 236-238) and `to_markdown` (lines 116-118) exist mainly to
serve this job. That is acceptable because the owner's plan (line 156) lists "scheduled audits via GitHub
Actions" as a Build 1 deliverable. But the design should justify them by that requirement, not by a gap CI
already closes.

Fix:
- Rewrite Problem item 2 to: the plan asks for scheduled audits, and nothing runs on a schedule today. Drop
  the "goes unnoticed" claim, or narrow it to runner drift.
- In Design 4 and the README, state that the scheduled job runs the demo's self-test (found exactly the
  planted problems, clean data passes), and that a real audit entry point, whose red means "data got worse",
  comes with the real source. Put this in the `shortcut:` comment the Risks table already promises (line 200).
  Build 2's README handles its n8n schedule the same way, so this is pattern-consistent.

### 2. Major: `after_safe_merges` simulates merges to compute a number the existing `Result` already holds

Scope: Design 2 (lines 98-108), metric table "After" column (lines 47-50), Implementation Plan (line 211),
Tests (lines 227-228).

`find_duplicates` skips rows with `merged_into` set, and survivors are never merged. Setting `merged_into` on
each `safe` duplicate and re-running therefore leaves exactly the `needs_review` matches, with the same
survivors. The "after" rate is `needs_review count / (live accounts - safe count)`, which is 26 / 2,026 from
the `Result` the step already has. The new function, its copy-the-rows contract and its three tests prove
something that holds by construction.

There is one way the re-run could add information: if a survivor were itself a `safe` duplicate (chained
matches). The current grouping makes that impossible (one survivor per base-domain group). If the author wants
to guard against a future grouping change, that is a test of `find_duplicates`, not a new public function.

Fix: compute the "after" row from the existing `Result` inside `duplicate_rate` (or a small arithmetic
helper) and drop `after_safe_merges` from the public API and the file list. Keep the Goal 2 answer-key check:
the remaining matches equal the planted `subsidiary` entries, which is already true of the `needs_review`
matches.

### 3. Major: duplicates are found and checked against the answer key in two places

Scope: Goal 2 (lines 60-61), Design 3 (lines 112-114), Design 2 (line 105).

After this change, `step_audit` runs `find_duplicates` (inside `duplicate_rate`) and compares the count with
`duplicate_accounts`. `step_dedupe` then runs `find_duplicates` again on the same rows and compares the exact
keys with the same answer key through `dedupe.score` (`demo.py` lines 165-167). The count comparison is weaker
than `score`, which already catches anything missing or extra. Build 1's stated proof is "single source of
truth" (plan line 156); two computations of the same answer, checked two ways, work against that and give two
places to update when the matching rules change.

Fix (smallest): in `step_audit`, call `find_duplicates` once. Build the two rate rows from that `Result` and
use `dedupe.score(result, key["duplicate_accounts"])` as the answer-key check, instead of a new count
comparison in `found_vs_planted`. Then either let `step_dedupe` reuse the same approach or leave it as it is.
Either way, there is one answer-key check for duplicates, and it is the exact one.

### 4. Nit: guarded merges copy Build 2's sync; name the copy and keep the URL detail out of the design

Scope: Design 5 (lines 154-177).

`POLICY`, `MockCRM`, `Synced` and `sync` repeat `outbound.py` lines 25-26, 80-105 and 295-308 almost line for
line. With two writers, a copy is cheaper than a shared abstraction, and importing `outbound` from `dedupe`
would couple two builds. That fits Ponytail. But the copy should be named: add a `shortcut:` comment that the
loop and the `Synced` type move into `gtm_guard` when the third guarded writer arrives (Build 5's calendar and
CRM writes, plan section 7 table).

Two smaller points:
- `step_guard` (`demo.py` lines 114-117) already shows `crm.merge_accounts` going to ASK against a pretend
  policy. Once dedupe sends real guarded merges, those rows show the same thing twice. Leaving them is fine;
  say so, or drop them in the same change.
- Lines 170-172 spell out the URL format, `quote(..., safe='')` and the payload key tuple. That is code. The
  design needs only: one declared write per `safe` match, ids and kind only in the body, refusals counted.

### 5. Nit: `completeness` placement is right, but the reason is speculative and "empty" now has two meanings

Scope: Design 1 (lines 86-96).

Line 88 puts the check in `dq_checks` "because Builds 2 and 5 will measure completeness too." Build 2 has
shipped and does not. The placement is right for a present-day reason: the plan gives Build 1 "All checks +
scorecard" in `dq_checks` (plan section 7 table), and every other row-level check lives there. Use that
reason.

Line 96 defines filled as not `None` and not blank after `strip()`. `null_rate` (`dq_checks` line 71) counts
only `None` and `""` as empty, so a whitespace-only `owner_id` is filled for `null_rate` and empty for
`completeness`. Two definitions of empty in one package will confuse the first reader whose numbers disagree.
Either share one `_filled` rule across both checks or state the difference in the docstring.

### 6. Nit: "after" completeness appears in the metric table and nowhere else

Scope: lines 47-50 versus Goals 1-2 (lines 58-62) and Design 3 (lines 112-114).

The table shows completeness after the safe merges (97.0%, 1,966 of 2,026), but no goal, suite row or test
produces it. A reader will look for it on the scorecard. Drop the cell, or say it is computed in the README
only.

### 7. Nit: cite where the metric comes from

Scope: line 43.

"The plan names both for Build 1" is correct, but the source is `deepseek_markdown_20261129_472529.md`
line 177, not the plan file used as this review's context, which has no metric line for Build 1. Link the
file and line so the next reader does not have to search.

### 8. Nit: the lazy `engine_link` import changes how the engine tests patch it

Scope: Design 4 (lines 148-150), Tests (lines 233-235).

`tests/test_demo.py` lines 59-66 patch `demo.engine_link.read_engine`. After the import moves inside
`step_engine`, `demo.engine_link` no longer exists at module level, so that test must patch
`warehouse.engine_link` instead. The plan lists `tests/test_demo.py` but not this change. One line in the
Tests section is enough. The approach itself is the smallest way to keep the engine token out of a scheduled
job, and line 193 explains why.

### 9. Nit: cite the owner's OK for the new workflow

Scope: Goal 4 (line 65), Design 4 (lines 120-146).

The project rule is no new tools or GitHub Actions without the owner's OK. The workflow reuses the two Actions
already pinned in `ci.yml` at the same SHAs, so no new Action is added, and the owner's plan lists "scheduled
audits via GitHub Actions" for Build 1 (plan line 156). Say both in one sentence under Goal 4, so a reviewer
does not have to work out whether approval is needed.

## Checked and not flagged

- `to_markdown` (lines 116-118): small, and the alternative (putting `to_html` output into the job summary)
  would depend on GitHub's HTML sanitizer handling `<style>` and the doctype. It is reasonable as long as
  finding 1's framing holds.
- Alternatives table (lines 186-194): the n8n, artifact-upload and install-the-engine rejections are sound
  and match the constraints.
- Non-goals (lines 72-82): they keep retry, idempotency, DLQ and alerting out of scope, which matches Build 2
  and the plan's Build 3 boundary.
- Every outside call goes through `gtm_guard`, and no new dependency is added. The audit path imports only
  standard-library modules and repo packages (checked across `packages/*` and `builds/*`).
