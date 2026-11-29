# Style review: 01b-scorecard-and-audits.md

Reviewer: Style Goldfish (EGM). Mode: REVIEW. Scope: whole file. Spec is lines 1-205. Implementation plan is lines 206-238.
Reader assumed: a new team member who knows little git or GitHub. The owner wants plain, short sentences.

Counts: 0 Blocker, 6 Major, 17 Nit.

## Major

### M1. Lines 64 and 151: the failure email does not go to "the repo owner"
- Severity: Major
- Affected scope: Goal 3 (line 64), Design section 4 (lines 150-151).
- Style rationale: The claim goes further than GitHub's behaviour. For a scheduled workflow, GitHub sends the failure email to the user who last changed the `cron` line in the workflow file. That person is not always the repo owner. They also get the email only if their notification settings allow it. Action: CALIBRATE. Suggested text: "A failed run emails the person who last edited the schedule line, if their GitHub notification settings allow it."

### M2. Lines 151-152 and 202: the 60-day pause applies to public repos
- Severity: Major
- Affected scope: Design section 4 (lines 151-152). Risks table row 3 (line 202).
- Style rationale: GitHub turns off scheduled workflows after 60 days with no activity in public repositories. Line 203 treats this repo as private, because it talks about paid minutes. If the repo is private, the row on line 202 describes a risk that cannot happen. Action: CALIBRATE. Say which kind of repo this is, then keep or drop the row to match.

### M3. Line 191 contradicts line 203 on cost
- Severity: Major
- Affected scope: Alternatives table, n8n row (line 191). Risks table, minute-cost row (line 203).
- Style rationale: Line 191 says Actions "runs for free on this repo". Line 203 lists Actions minutes on a private repo as a cost. Only one of these can be true. Action: CALIBRATE line 191, for example "uses the repo's included Actions minutes". Line 191 also has the filler word "actually" ("would never actually run"). Cut it.

### M4. "Plan" means two different things
- Severity: Major
- Affected scope: lines 7, 37-38, 72, 173, 194.
- Style rationale: "The plan" (lines 7, 38, 39, 194) is the owner's project plan. "Merge plan" (lines 37, 72, 173) is the file `dedupe` writes. Line 37 uses both in one sentence: "`dedupe` writes a merge plan ... the 'merge guardrail' in the plan". A new reader cannot tell which plan line 38 means. Fix: say "the project plan" every time, or add the term to "Words used here".

### M5. "Audit" means three different things
- Severity: Major
- Affected scope: lines 22, 23, 60, 63, 66, 142, 175-177, 229, 234.
- Style rationale: "Audit" is used for (a) the `audit` demo step and `make audit`, (b) the scheduled workflow, and (c) the audit records that `gtm_guard` writes ("every one is refused and audited", "every CRM audit record is a deny"). Line 66 reads as if the scheduled audit refuses merges. Fix: keep "audit" for the step and the workflow. Use "logged in the guard's audit log" for (c), and define that once in "Words used here".

### M6. Lines 170-173: one dense sentence carries the whole API contract
- Severity: Major
- Affected scope: Design section 5, lines 170-173.
- Style rationale: One sentence holds an inline `Action(...)` call, an f-string URL, a tuple and a body spec. That is hard to read and hard to check. Fix: move the `Action(...)` call into the code block above it. Then use short sentences: "One write per `safe` match." "The body is `{duplicate_id, survivor_id, kind}`." "A refused write is counted. `sync` then moves on to the next match." The phrase "the run goes on" is vague. Say what continues.

## Nit

### N1. Lines 3-5: undefined governance terms
"Governed by Ponytail (... `ebd8654`, full mode)" names a tool and a mode that are never explained. Add one clause on what Ponytail is, or link to it, and say what "full mode" changes for this spec.

### N2. Lines 7-9: one long list-sentence with undefined terms
This sentence packs in eight deliverables. "DQ" (line 8) and "seal check" (line 9) are not defined. Write "data-quality (DQ)" once. Add a short gloss for "seal check", for example "the engine's check that the plan was not changed".

### N3. Lines 10-11, 37: "PR" is git jargon
The owner is new to git. Spell it out once: "pull request (PR) 1".

### N4. Lines 19, 106-107, 170: "survivor" is not defined
"Survivor" is used as a defined term but is not in "Words used here". Add: "Survivor: the account a duplicate is merged into."

### N5. Line 21: "fail-closed" and "rule GG6"
Both are jargon for a new reader. Replace "fail-closed" with "it refuses when unsure". Say what GG6 is, or link the rule list.

### N6. Line 38: "is not shown"
This is vague. Say "is never exercised" or "has no code path that uses it".

### N7. Lines 39, 69: "README contract" is not defined
Link the section of the project plan that lists the required README parts. Line 181 lists those parts. Point to that line instead of using the term.

### N8. Lines 53, 60, 176: "proves" overstates
A check or a test compares values. It does not prove them. Use "checks" on lines 60 and 176.

### N9. Line 53: "both are 100% and 0%" pairs values with metrics by position
Write "completeness is 100% and the duplicate rate is 0%". This claim depends on Goal 2's clean-data run. Name the test that shows it (CALIBRATE).

### N10. Lines 60-62: answer-key names are not explained
`missing_owner`, `duplicate_accounts` and `subsidiary` appear without saying they are keys in the sample generator's answer key. Add "answer key" to "Words used here", with one line on where it comes from.

### N11. Lines 64, 151: "red run"
This is GitHub UI slang. Write "a failed run (shown with a red X on the Actions tab)".

### N12. Line 65: "no new Actions"
"Actions" here means third-party action packages, not the GitHub Actions product. Write "no new third-party actions (`uses:` steps) beyond the two `ci.yml` already pins".

### N13. Line 70: the list reads as if ruff and mypy are kinds of test
Split it: "`make test` keeps 100% line and branch coverage and includes negative tests. `ruff` and `mypy --strict` pass."

### N14. Lines 18 and 96: "filled" is defined twice, with different wording
Line 18 says "not null and not blank text". Line 96 says "not `None` and, for text, not blank after `strip()`". Keep the exact definition in one place and refer to it from the other.

### N15. Lines 94, 112: fragments and unclear position words
"Name `completeness`." (line 94) is a fragment. Write "The check is named `completeness`." In "gains the three rows, first" (line 112), "first" is unclear. Write "adds three rows at the top of the suite".

### N16. Lines 148-152: one paragraph covers four topics
The paragraph covers no install, the moved import, the exit code and GitHub's limits on schedules. Split it into short sentences, one topic each. "Default branch" (line 151) is git jargon. Write "the `main` branch". Line 213 calls the same change a "lazy `engine_link` import". Use the plain wording from line 149 in both places.

### N17. Plan section wording (lines 206, 229, 233-235)
- Line 206: "Implementation Plan" uses title case. Every other heading uses sentence case. Use "Implementation plan".
- Line 229: "a broken approver is a no" is vague. Write "an approver that raises an error counts as a no".
- Line 233: "fails its own way" is vague. Write "fails with its own message".
- Lines 234-235: "with `gtm` unimportable" is jargon. Write "with the engine package not installed".
- Line 203: "About one minute a day" is an estimate. Mark it as one ("estimated"), or cite the run time of an existing `ci.yml` job (CALIBRATE).

## Checked and kept (not findings)
- Line 10: "a tampered plan is refused" cites `tests/test_warehouse.py`. KEEP.
- Lines 47-50: the percentages match their counts (80/2,080 = 3.8%, 26/2,026 = 1.3%, 1,966/2,026 = 97.0%). KEEP.
- Lines 135, 138: the pinned action versions v7.0.1 and v7.1.0 match `.github/workflows/ci.yml`. KEEP.
- Line 204: `ci.yml` installs the engine and runs `make demo`, so the mitigation holds. KEEP.
