# Intermediate zoom-out review (Stage 8): 01b-scorecard-and-audits.md, draft 2

Reviewer: Skeptical Architect (Zoom Out Goldfish), Mode: REVIEW. Standard: zoom-out-standard.md.
Target: `docs/designs/01b-scorecard-and-audits.md`, draft 2 (364 lines), read whole.
Also read: the draft 1 to draft 2 diff (`git diff HEAD~1`), the Stage 5-7 reports (`zoom_out_part1.md`,
`zoom_out_part2.md`, `comprehension_report.md`, `critic_design.md`, `critic_structural.md`,
`style_report.md`), the two readiness reports in the same folder, and the GoldfishContext files
(`dedupe.py`, `dq_checks/__init__.py`, `scripts/demo.py`, `ci.yml`, `sample_data/__init__.py`, `Makefile`).
Ran: the sample generator, `dedupe`, `dq_checks.completeness` and the working-tree `demo.dq_suite` /
`found_vs_planted` over 60 seeds (20261101-20261130, 20270101-20270130) at 2,000, 200 and 100 accounts.

## Context sufficiency (prerequisite)

Passes. The objective (finish Build 1: metric-led scorecard, scheduled audit, guarded merges, README) and
the reason (trust in the CRM, lines 51-53) are clear. The new "Words used here" entries (lines 20-47) close
the comprehension gaps from Stage 6.

## Summary

| # | Severity | Scope | One line |
| --- | --- | --- | --- |
| 1 | Major | Lines 60-61, 94-95, 191-194, 217, 290, 353-354 | The `--seed` fix does not do what the text says: every check gives the same numbers on every seed. |
| 2 | Major | Lines 17-18 | The owner's "fold in after" OK is stretched to cover a new workflow; cite the plan and the reused Actions instead, or ask. |
| 3 | Major | Lines 96-98, Risks (285-296) | The only alert is an email to "whoever last edited the schedule line"; the file is committed by Claude, so that may be nobody. No risk row. |
| 4 | Nit | Lines 198-222 vs 289, 323 | The workflow block has no `shortcut:` comment, though Risks and Files promise one. |
| 5 | Nit | Lines 159-160, 258-261, 358 | "Dedupe runs once" holds inside the audit step only; the dedupe step still runs and scores it again. |
| 6 | Nit | Lines 141-144 | `live` is a second input that can disagree with the `Result` it describes. |
| 7 | Nit | Lines 80-82, 338 | At the test size (200) the "after" row passes on planted data; the text says planted data misses. |
| 8 | Nit | Lines 342-343 | The no-engine subprocess test does not say `--out` or `--accounts`, so it writes to the repo's `out/` at 2,000 accounts. |
| 9 | Nit | Lines 250-251 | A non-refusal CRM error stops the run with no merge plan written; the partial-write case is not named. |
| 10 | Nit | Line 350; working tree | The summary says stages 5 to 9 are done while Stage 8 runs, and the code for draft 2 is already in the working tree. |

No Blockers.

## Audit of the draft 2 changes

What each earlier Major became, and whether the fix holds:

| Earlier finding | Draft 2 change | Holds? |
| --- | --- | --- |
| Zoom out 1 / critic Major 1 / part 2 #1: schedule re-runs CI | Date as seed (lines 60-61, 94-95, 189-194, 218) | No. See finding 1. |
| Zoom out 2: `after_safe_merges` simulates merges | Formula in `duplicate_rates` (lines 147-149), row in Alternatives (281) | Yes. Less code. |
| Zoom out 3: duplicates checked twice | `dedupe.score` in the audit (163-164), one `find_duplicates` call per audit (159-160) | Partly. See finding 5. |
| Critic Major 2: "Checks failed" on every green run | Audit result line first in `scorecard.md` (184-187) | Yes. |
| Critic Major 3 / readiness Blocker: lazy import breaks a test | Patch target named (292, 341) | Yes. |
| Critic Major 4: no-engine claim untested | Subprocess test with `gtm` blocked (293, 342-343) | Yes. See finding 8 for a detail. |
| Part 2 #2: plan holds counts only | Per-match `crm` outcome (252-253), only `GuardRefused` caught (250-251) | Yes, with finding 9. |
| Structural 2-3: no Alternatives/Risks for merges | Rows at 282, 295-296 | Yes. |
| Style M1, M2, M3: email, 60-day pause, cost | Lines 96-98, 229-230; pause dropped | Partly. See finding 3. |
| Comprehension 1-5 | Terms at 20-47, Makefile in Files (316), README contract at 64-67 | Yes. |

Scope check: the fixes add `--seed`, `AUDIT_ARGS` in the Makefile, the audit result line, the per-match
`crm` field, a SHA-equality test and the no-engine test. They remove `after_safe_merges`, `Synced` and the
60-day README note. Net scope is about the same as draft 1. No new tool, dependency, third-party Action or
secret is added. Every outside call still goes through `gtm_guard`. Of the additions, only `--seed` is not
earning its place (finding 1).

## Findings

### 1. Major: the seed changes which rows are planted, not anything the checks measure

Scope: Problem item 2 (lines 60-61), Goal 3 (lines 94-95), Design 4 (lines 191-194), the workflow step name
(line 217), Risks row 2 (line 290), EGM summary (lines 353-354).

Draft 2 answers "the daily job re-runs CI" by passing the date as the seed, and claims that "each run tests
the audit on new planted data" so "a check that only works for the default seed" gets caught. I ran the
working-tree `dq_suite` and `found_vs_planted` on 60 seeds at 2,000 accounts. All 60 gave one outcome: the
same `observed` value for every check (completeness 0.971154, duplicate rate 0.038462, after rate 0.012833,
row count 2,080, owner nulls 0.028846, 60 orphan contacts, 100 stale signals), no mismatches, and clean data
passing. At 200 and 100 accounts the duplicate, safe, `needs_review` and incomplete counts were also the
same on every seed.

The reason is in `sample_data.generate`: every planted count is a fixed share of `n_accounts`
(`n * 4 // 100`, `n * 3 // 100`, `len // 100`, `len // 20`), duplicate kinds cycle by `j % 3`, and names
and domains come from the row index, not the RNG. The seed only picks which ids carry the problems, plus
verticals, regions, owners and timestamps. Every new and existing check is count-based, so it cannot tell
seeds apart. The one seed-sensitive comparison is `dedupe.score`, which compares ids. It passes on every
seed by construction, because the planted ids are what the generator writes into the key.

So the "30 seeds passed by hand" line (193-194, 290) is not evidence of much, and the daily job still does
close to what CI does. The fix also adds a CLI flag, a Makefile variable and a test, and it makes a red run
depend on the date, which a reader has to reproduce by hand.

Fix (pick one, owner's call):
- Smallest: drop `--seed` and `AUDIT_ARGS`. Keep the schedule because the plan asks for it. Say plainly
  that it is a daily self-test of the audit and toolchain, and that a real audit comes with Build 3. This is
  the "zero-work option" from `zoom_out_part2.md` finding 1.
- Or keep `--seed` and rewrite lines 60-61, 94-95, 193-194 and 290 to say what varies (which rows are
  planted, plus owners, verticals and timestamps) and what does not (every count and rate). Put the seed in
  the audit result line (line 185) so a red run names it.

### 2. Major: the owner's approval is stretched to cover the new workflow

Scope: lines 17-18 ("that approval covers the new workflow file"); Goal 5 (line 99).

The project rule is no new tools, dependencies or Actions without the owner's OK. The cited approval is the
owner's "Yes fold in after" in project chat, which answers whether to fold the rest of Build 1 in after
Build 2. Reading it as approval for a new scheduled workflow, which spends private-repo minutes every day,
is an inference the doc presents as a fact. The earlier reports (zoom out 9, critic Minor 8) asked for a
different and stronger citation: the plan lists "scheduled audits via GitHub Actions" for Build 1, and the
workflow reuses the two Actions `ci.yml` already pins, so no new Action is added.

Fix: replace the clause with that two-part reason. If the daily minutes need an explicit OK, ask the owner
in one line and record the answer. Do not attribute the scope to the chat message.

### 3. Major: the failure email may reach nobody, and no risk row says so

Scope: Goal 4 (lines 96-98), Risks table (lines 285-296), EGM summary (line 361).

Draft 2 fixed the wording: GitHub emails the user who last changed the cron line. It did not carry over the
second half of `critic_design.md` Major 4: "With Claude committing the file, this needs checking." The
commits in this repo are authored as `Claude <noreply@anthropic.com>`, which is not a GitHub account, so the
person GitHub picks may be the PR merger, someone else, or nobody. Notification settings can also turn it
off. The non-goals rule out Slack and other alerts (line 114), so this email is the job's only push signal.
A daily job that fails without anyone hearing about it gives the trust the Problem asks for only to someone
who looks at the Actions tab.

Fix: add a Risks row: "The failure email may go to no one (the cron line was committed by Claude)." For the
mitigation, either say the Actions tab is the signal and the README tells the owner to check it, or check it
once with a deliberately failing run after merge. Do not add an alerting step; that is new scope.

### 4. Nit: the workflow block has no `shortcut:` comment

Scope: Design 5 YAML (lines 198-222) against Risks row 1 (line 289) and Files (line 323).

Line 289 and line 323 both say `audit.yml` carries a `shortcut:` comment ("sample data, not a live
warehouse"). The YAML block is otherwise complete enough to copy, and it has no such comment. The workflow
tests (lines 344-346) do not check for it either. Add the comment line to the block so the spec and the file
match.

### 5. Nit: "dedupe runs once" is true only inside the audit step

Scope: Design 3 (lines 159-160), Design 6 (lines 258-261), EGM summary (line 358).

`step_audit` now runs `find_duplicates` once and checks it with `dedupe.score`. `step_dedupe` still runs
`find_duplicates` again on the same warehouse rows and scores it against the same key (`scripts/demo.py`
`step_dedupe`), and draft 2 adds the CRM sync there. So a full `make demo` finds and checks duplicates twice.
`zoom_out_part1.md` finding 3 allowed leaving `step_dedupe` alone, so this is acceptable. But line 358 reads
as if the duplication is gone. Either say "once per step" or note that `step_dedupe` keeps its own check
because `--only dedupe` must work alone.

### 6. Nit: `duplicate_rates` takes `live` separately from the `Result`

Scope: Design 2 (lines 141-144).

`live` is "the number of live accounts the result came from", passed by the caller. Nothing stops a caller
from passing a count that does not match the `Result`, for example one that includes the `unusable` rows that
`find_duplicates` skipped (`critic_design.md` Minor 6, which draft 2 does not answer). The smallest fix is
one sentence: "`live` counts rows with empty `merged_into`, `unusable` ones included; the sample has none."
Changing the signature is not needed.

### 7. Nit: at 200 accounts the "after" row passes on planted data

Scope: Primary metric (lines 80-82), Tests (line 338).

At 200 accounts the after rate is 2 of 202 = 0.99%, under the 1% target, so the row prints `pass` in the
planted run. This is `readiness_codebase.md` finding 5, still open in draft 2. The audit gate is unaffected,
because other planted checks fail. Line 338 should give the 200-account values the demo test asserts, and
lines 80-82 should say "on the 2,000-account sample".

### 8. Nit: the no-engine test does not set its output folder or size

Scope: Tests (lines 342-343).

`scripts/demo.py --only audit` defaults to `--out <repo>/out` and 2,000 accounts. A subprocess test with
those defaults writes into the repo's `out/` folder during `make test` and runs the full sample. Say it
passes `--out <tmp> --accounts 200`, like the existing demo tests.

### 9. Nit: a CRM error that is not a refusal leaves no merge plan

Scope: Design 6 (lines 250-251), Non-goals (line 116), shortcut list (lines 323-324).

"Any other error stops the run" is the right choice. But then `merge_plan` is never written, and any merges
already written are recorded nowhere. `zoom_out_part2.md` finding 2 asked the spec to say which way it goes.
With a mock CRM this cannot happen in practice. Add "a CRM error mid-run leaves no plan" to the existing
`dedupe.py` shortcut on retry and dead-letter queues (line 324). No code change.

### 10. Nit: review stages and implementation are out of step

Scope: EGM summary (line 350); working tree.

Line 350 says draft 1 "went through stages 5 to 9", but this Stage 8 review is running on draft 2 now, so
the line is premature. Separately, `git status` shows the draft 2 design already implemented and uncommitted
in `dedupe.py`, `dq_checks/__init__.py`, `scripts/demo.py`, the `Makefile` and three test files. Any change
that comes out of findings 1-9 (for example, dropping `--seed`) has to go into that code as well as the
spec. List the stages that actually ran on each draft.

## Checked and not flagged

- Altitude: signatures, one YAML block, one Markdown format sample and short bullets. The escaping rule
  (line 181) and the URL-quoting test (line 336) are small and tied to named risks. No pseudocode.
- Placement: `completeness` sits in `dq_checks` next to `null_rate` and uses the same empty rule (lines
  32-34, 134). `duplicate_rates` sits in `dedupe`, which already imports `dq_checks` for `score`.
- The lazy import (lines 225-227) is the smallest way to keep the engine token out of the scheduled job. The
  Alternatives row (line 280) and the `ci.yml` row (line 277) say why.
- The cron comment (line 202) is correct: 14:17 UTC is 06:17 PST and 07:17 PDT.
- The summary step's fallback (line 221) exits 0 and writes a line when the scorecard is missing.
- The metric numbers (lines 77-78) match the generator and are the same on every seed (finding 1).
