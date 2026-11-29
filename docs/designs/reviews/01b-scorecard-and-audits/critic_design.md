# Design critic review: 01b-scorecard-and-audits.md (lines 1-205)

Reviewer: EGM Design Critic (goldfish, fresh context). Mode: REVIEW.
Standard: feature-spec-standard.md. Scope: everything before "## Implementation Plan".

## Numbers checked against code and sample data

Run with `PYTHONPATH=packages:builds/01_revenue_data`, `sample_data.generate(2000)`, also through the SQLite warehouse load:

| Spec claim (line) | Measured | Result |
| --- | --- | --- |
| 2,080 rows, 80 planted duplicates (45) | 2,080 rows, 80 matches, 80 answer-key entries | correct |
| Completeness now 97.1%, 2,020 of 2,080 (49) | 2,020 / 2,080 = 97.115%; only `owner_id` is ever empty (60 rows) | correct |
| Completeness after 97.0%, 1,966 of 2,026 (49) | 1,966 / 2,026 = 97.04% | correct |
| Duplicate rate now 3.8%, 80 of 2,080 (50) | 3.846% | correct |
| Duplicate rate after 1.3%, 26 of 2,026 (50) | 26 / 2,026 = 1.283%; all 26 are `subsidiary` | correct |
| 54 safe merges (47) | 27 spelling + 27 domain_alias, all `safe` | correct |
| 60 no owner, 26 need a person (52) | 60 `missing_owner`, 26 `needs_review` | correct |
| Clean data 100% and 0% (53) | 2,000 / 2,000 complete, 0 matches | correct |
| Incomplete = `missing_owner` (60) | same set of ids, not only the same count | correct |
| 9 tables (7, 10) | warehouse has 9 (8 sample tables + `engine_link`) | correct |
| Six existing checks (33) | `dq_suite` has 6 | correct |
| No merged rows in the sample | `already_merged` = 0, so "live" = all rows here | correct, but see Minor 6 |

The sample generator places duplicates after the missing owners (`sample_data/__init__.py:88`), so no duplicate has a missing owner, and no subsidiary's survivor is a safe duplicate. That is why the "after" figures come out this cleanly. It holds by construction, not by chance.

## Findings

### Major 1: Problem 2 is not true, and the schedule cannot detect anything CI does not already catch (lines 35-36, 63, 77-78, 148-152)

Line 35-36 says a broken check "goes unnoticed until someone runs `make demo` by hand." `ci.yml` already runs `make demo PY=python` (which includes the audit step) on every push to `main` and `build/**` and on every PR, on 3 Python versions. The audit's inputs are a seeded generator plus repo code. Neither changes between pushes, so a daily run with no new commit gives the same answer as the last CI run. The only things that can change it are the runner image and the floating `python-version: "3.13"` patch release. Lines 77-78 admit the job audits sample data, but the spec still offers the schedule as the fix for Problem 2.
Recommendation: rewrite Problem 2 honestly. The plan (section 8) asks for "scheduled audits via GitHub Actions", and this job shows the mechanism that will matter once Build 3 adds a real source. Day to day it catches only runner or Python drift. State that in Goals and in the README. Otherwise a reader will think the schedule watches data quality.

### Major 2: Every green run shows "Checks failed" on its summary page (lines 52, 58-59, 116-118, 143-145, 151)

On planted data the suite is meant to fail: `step_audit` returns `not report.passed` (demo.py), and the spec's own targets miss on purpose (line 52). `to_html` writes "Checks failed" when `passed` is False, and the spec says `to_markdown` copies that verdict line (line 116). So every daily run is green, yet its summary page says "Checks failed" and lists FAIL rows. The console output says "FAIL (planted, expected)", but the scorecard does not. A reader cannot tell a good run from a bad one by looking at the summary. Without a fix, people learn to ignore the page.
Recommendation: specify what the Markdown says about the audit outcome, separately from the suite verdict. For example, add a first line "Audit: planted problems found exactly, clean data passes: yes/no", or mark expected failures as "FAIL (planted)". Add a test for it.

### Major 3: Moving the `engine_link` import breaks an existing test, and the mitigation says that test still runs (lines 149-150, 204)

`tests/test_demo.py:59-63` (`test_demo_fails_when_the_engine_files_are_refused`) calls `monkeypatch.setattr(demo.engine_link, "read_engine", refuse)` and `demo.engine_link.EngineLinkError`. Once the import moves inside `step_engine`, the `demo` module no longer has an `engine_link` attribute, so the test fails with an AttributeError. The risk row at line 204 says "its refusal test still run[s]" with no change.
Recommendation: say the test must patch `warehouse.engine_link.read_engine` instead. A call-time `from warehouse import engine_link` returns the same module object, so the patch still works. Keep coverage at 100% for the lazy-import line.

### Major 4: The audit's safety claim has no test, and the risk table leaves out the job's own failure modes (lines 148-152, 196-204)

"Installs nothing and needs no engine checkout" is true only while `demo.py` and everything it imports at the top level (`dedupe`, `outbound`, `eval_harness`, `warehouse`) stay standard library and engine-free. Nothing enforces that. A later top-level import of `gtm` or `jsonschema` turns the scheduled job red with an ImportError, which looks the same as "a check broke." The risk table also leaves out:
- `cat out/scorecard.md` under `if: always()` fails and adds a second red step when the audit crashes before writing the file.
- The audit.yml SHAs are copies of the ci.yml SHAs ("same SHA as ci.yml"), so there are two places to bump, and they will drift.
- Who gets the failure email. For scheduled workflows, GitHub emails the user who last changed the cron line, not "the repo owner" (Goal 3, line 64). With Claude committing the file, this needs checking.
Recommendation: add a CI test that runs `make audit` (or `demo.main(["--only", "audit"])`) in a process where the engine import is blocked. One option is `sys.modules["gtm"] = None` in a subprocess. Guard the `cat` with `test -f`. Name the SHA duplication as a `shortcut:`. Correct who gets the email.

### Minor 1: The 60-day pause does not apply to a private repo (lines 151-152, 202)

GitHub auto-disables scheduled workflows after 60 days without activity only in public repositories. Plan section 12 says `gtm-stack` is private. The risk is real only if the repo goes public for the portfolio. Say that, or drop the row.

### Minor 2: "Runs for free" contradicts "minute cost" (lines 191, 203)

Line 191 says Actions "runs for free on this repo". Line 203 lists a minute cost on a private repo. On a private repo, about 30 minutes a month falls inside the free plan's included minutes. Pick one statement and give that figure.

### Minor 3: The targets are not justified (line 49)

"At least 98%" and "at most 1%" have no source. Plan sections 8 and 9 name the metrics but give no targets. The existing `null_rate:owner_id` check uses max 0.0, which disagrees with a 98% completeness floor. Either say the targets were chosen so the planted data misses them and a team would set its own, or link the owner's decision.

### Minor 4: The "after" completeness figure is not produced by any check (lines 49, 58-59, 112-113)

The table reports "Completeness after: 97.0%", and §6 copies "the metric table" into the README. Goal 1 and §3 add only three rows, and none of them computes completeness after the merges. So the README would carry a number that no code produces or tests. The figure also drops below "Now", and the spec does not explain why: all 54 removed rows were complete, while the 60 incomplete rows stay over a smaller base. Either add a `completeness:after_safe_merges` row or drop the cell, and add the explanation.

### Minor 5: Two different rules for "empty" (lines 18, 96)

`completeness` treats whitespace-only text as empty (`strip()`). `null_rate` treats only `None` and `""` as empty (`dq_checks/__init__.py`). An `owner_id` of `" "` passes `null_rate:owner_id` and fails `completeness`, so the two rows on one scorecard disagree. Align the rules, or name the difference.

### Minor 6: The denominator and count recovery are unspecified (lines 60-61, 105-108, 112-114)

- `CheckResult.observed` is a rate. The answer-key comparison has to turn it back into a count. The existing `null_rate` comparison does `round(observed * len(tables["accounts"]))`, which uses all rows. The new rows are on live rows. The two are equal only because the sample has 0 merged rows. State that the count is rate times live rows, or carry the count in `detail`/`observed`.
- `find_duplicates` skips `unusable` rows (bad domain or `source_ids`), but `duplicate_rate` divides by all live accounts. Unusable rows therefore lower the rate while hiding duplicates. State it, or exclude them from the denominator.
- With `--accounts 10` the sample plants no subsidiary, so the "after" check passes on planted data. The gate still holds because other planted checks fail, but the Goal 2 comparison should be shown to hold at the test sizes (100 and 200). I checked: subsidiary counts of 1 and 2 match the needs_review counts.

### Minor 7: Alternatives table is missing the smallest candidates (lines 186-194)

The standard requires that viable alternatives be considered. Missing:
- Add `schedule:` to `ci.yml`. That is a 2-line change, smaller than a new workflow plus an import move. The rejection would be that it puts the engine token in an unattended job and runs 3 matrix legs. Say so.
- No schedule at all, relying on CI on push, with the plan item met later by Build 3's real source.
- A different duplicate-rate definition: duplicate groups over distinct companies, instead of duplicate rows over live rows.

The `n8n` row's rejection is valid. The README "Why this and not X" list in §6 (line 182) leaves out the "model" option the plan's README contract names (plan section 9.2). It also leaves out "how to run (demo + real)": §6 lists only demo commands.

### Minor 8: The plan's approval for the new workflow is not cited (lines 63-65, 120)

The project constraint says no new GitHub Actions without the owner's OK. Plan section 8 asks for "scheduled audits via GitHub Actions", and no new third-party Action is added. The spec should say so in one line, so a reviewer can see that the new workflow file is covered.

### Minor 9: Cron at the top of the hour (line 126)

GitHub delays, and sometimes drops, scheduled runs at :00 when load is high. The comment is also wrong half the year: 14:00 UTC is 07:00 Pacific during daylight time. Use an off-the-hour minute, such as `17 14 * * *`, and word the comment "06:00 PST / 07:00 PDT".

### Nit 1: Markdown escaping covers only `|` and newline (lines 116-118, 201)

The step summary renders GitHub Markdown and some HTML. A `detail` holding backticks, `<`, or `*` changes how it displays. GitHub sanitizes the HTML, so this is not a security risk, and today's data is generated. Either escape `<`, `>` and backticks as well, or name this as a shortcut.

### Nit 2: Second copy of the guarded-sync pattern (lines 156-177)

`Synced`, `MockCRM` and the refuse-and-count loop repeat `outbound.py:80-308` almost line for line. Two copies are acceptable under Ponytail. Build 5 (calendar and CRM writes) would make a third. Add a `shortcut:` naming the extraction into `gtm_guard` when that third copy appears. Plan 9.4 asks for the guard pattern to be shown "generalized, not copied".

### Nit 3: `merge_plan` signature change (line 173)

`merge_plan(result, synced)` makes `synced` required, which breaks `tests/test_dedupe.py:81`. The Implementation Plan may cover this, but the design should say whether `synced` is optional.

## Standard compliance

- Problem statement: present. Item 2 is wrong (Major 1).
- Goals and non-goals: present and specific.
- Architecture: present. The scorecard's audit-outcome display is missing (Major 2).
- Alternatives: present. The smallest candidates are missing (Minor 7). No rejection is attributed to a maintainer.
- Risks: present. Rows are missing for the job's own failure modes (Major 4), and one row does not apply to a private repo (Minor 1).
