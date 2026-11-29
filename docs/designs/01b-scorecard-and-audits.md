# Build 1, part 2: data-quality scorecard, scheduled audits and guarded merges

Status: draft 3, revised after the EGM review and its re-checks (summary at the end). Governed by Ponytail
(DietrichGebert/ponytail at `ebd8654`, full mode, the default level): build the smallest change that fully
solves the problem. Every known limit is named in a code comment of the form
`shortcut: <the limit>, <when to upgrade>`.

## Where this fits

The owner's build plan (in the project files, not in this repo) describes Build 1 as: a mock CRM and a
SQLite warehouse with the 9-table model, identity resolution, dedupe with merge guardrails, a data-quality
(DQ) scorecard in HTML, scheduled audits via GitHub Actions, and a read-only load of the engine's sealed
plans into the `engine_link` table.

Two earlier pull requests (PRs) shipped part of that. PR 1 shipped the warehouse, the 9 tables and the
`engine_link` load (a tampered plan is refused: `tests/test_warehouse.py`). PR 2 shipped dedupe
([01-duplicate-detection.md](01-duplicate-detection.md)). This spec covers the rest. The owner approved
folding it in after Build 2 (project chat, Nov 29, 2026: "Yes fold in after"), and the plan itself names
"scheduled audits via GitHub Actions". The new workflow uses only the two Actions `ci.yml` already pins.

## Words used here

- **The engine**: the GTM Engine, a separate private repo this stack is built around. This repo installs it
  at one pinned commit as the Python package `gtm`, and only reads from it. CI checks it out with a secret,
  read-only token, `ENGINE_READ_TOKEN`.
- **Sample data**: `packages/sample_data` makes the same 9 tables from a seed number. With the default seed
  (`20261129`) the numbers are the same on every machine. It **plants** known problems and lists them in an
  **answer key**: `missing_owner` (account ids with no owner), `duplicate_accounts` (entries like
  `acc-0101>acc-0007:subsidiary`, meaning duplicate, survivor and kind) and others. With `plants=False` it
  makes **clean data** with no problems.
- **Live account**: an `accounts` row whose `merged_into` is empty. Merged rows are kept, because merges
  never delete, but they are not counted.
- **Complete account**: a live account where all six CRM fields are filled: `domain`, `name`, `segment_id`,
  `region`, `employees`, `owner_id`. Filled means not null and not the empty string, the same rule
  `null_rate` already uses.
- **Duplicate**: a live account that `dedupe.find_duplicates` matches to a **survivor** (the record that
  stays). A match is `safe` (same name, so it can merge once a person approves) or `needs_review` (a
  different name on the same base domain, which may be a separate company). Every planted `subsidiary`
  entry is a `needs_review` match.
- **`gtm_guard`**: the shared fail-closed check for every outside call: anything not declared is refused. A
  declared write (rule GG6) runs only if the `approve` function, which stands for a person, says yes. With
  no `approve` function it is refused. Every decision goes to an audit log.
- **The audit step**: `make audit`, the first step of `make demo`. It builds the warehouse from sample data,
  runs the DQ checks, and checks the result against the answer key. It also runs the same checks on clean
  data. It passes (exit code 0) when the planted problems are found exactly and clean data passes every
  check. On planted data the checks themselves fail, on purpose.
- **Scorecard**: the audit step's report: `out/scorecard.html`, `out/scorecard.json` and, new here,
  `out/scorecard.md`.

## Problem

Sales, CS and finance need to trust the CRM before they use it. Two things break that trust: accounts with
missing fields (an account with no owner is work nobody picks up) and duplicate accounts (two reps work one
company, and revenue is split across two records).

What exists today:

1. `out/scorecard.html` is a raw table of six checks (row count, schema, owner nulls, orphan contacts,
   signal freshness, billing freshness). It does not show Build 1's metric, so a reader cannot tell how
   complete the CRM is or how many duplicates it holds.
2. CI runs the audit on every push, always on the same seed, so always on the same accounts. Nothing runs
   it on a schedule, and nothing tests it on accounts it has not seen.
3. `dedupe` writes a merge plan but never sends a merge to the CRM, so the plan's merge guardrail (CRM
   writes go through `gtm_guard`) is not shown.
4. `builds/01_revenue_data/` has no README. The plan's README contract says each build's README covers: the
   business problem, the internal customer, a diagram, how to run it, "Why this and not X" (code vs. n8n vs.
   a native CRM workflow vs. a rule vs. a model), the metric, what was learned, and how it connects to the
   engine.

## Primary metric

**CRM completeness % and duplicate rate**, both on live accounts. The plan names these two for Build 1.

On the 2,000-account sample (2,080 rows, because the 80 planted duplicates are added on top):

| Measure | Now | Projected, if the 54 safe merges are approved | Target |
| --- | --- | --- | --- |
| Completeness | 97.1% (2,020 of 2,080) | not measured | at least 98% |
| Duplicate rate | 3.8% (80 of 2,080) | 1.3% (26 of 2,026) | at most 1% |

The targets are this build's choice, set so the planted data misses them and clean data meets them; they
are two named constants the owner can change. The planted data misses both on purpose: 60 accounts have no
owner, and 26 duplicates need a person to decide. "After" is worked out from the dedupe result, never by
changing the warehouse. Merging does not fill missing fields, so completeness after merges is not a
measure here.

## Goals

1. The scorecard leads with the metric: completeness, duplicate rate, and the duplicate rate projected for
   when the safe merges are approved (named `duplicate_rate:if_safe_merges_applied`, marked "projected"), each with its target, before the six existing checks.
2. The audit step checks each new number against the answer key. The incomplete accounts must number
   `len(missing_owner)`. The duplicates must be exactly `duplicate_accounts` (using `dedupe.score`, which
   already compares them one by one). The duplicates left after the safe merges must number the planted
   `subsidiary` entries. On clean data every check passes.
3. The audit step takes a `--seed`. A scheduled GitHub Actions workflow runs it every day with that day's
   date as the seed. It can also be started by hand. A new seed changes which accounts carry each planted
   problem and every generated name, domain and id; the planted shares stay fixed, so the counts stay the
   same. Each run therefore checks that the audit finds the right accounts, not only the right counts.
4. The workflow puts the scorecard on the run's summary page, with a first line that says whether the
   audit found exactly what was planted, and with which seed. A failed run is red in the Actions tab.
   GitHub also emails the person who last edited the schedule line, if their notification settings allow
   it; the README says where to look either way.
5. The workflow has read-only repo access, no secrets and no new Actions.
6. Each safe merge is sent to a mock CRM through `gtm_guard` as a declared write. With no person's yes,
   every one is refused and audited, and nothing is written. The merge plan records what happened to each
   match and stays `applied: false`.
7. `builds/01_revenue_data/README.md` follows the README contract.
8. `make test` stays at 100% line and branch coverage with negative tests, ruff and mypy strict.

## Non-goals

- Applying merges or filling missing owners. A person does both. Build 2 already routes unowned leads by
  round robin.
- Sending `needs_review` matches to the CRM. They need a person's judgment first, so they stay in the plan
  as `not_sent`.
- Auditing a live CRM. The audit runs on sample data, so a red run means a check broke, not that real data
  got worse. A real warehouse source lands with Build 3. Named as a shortcut.
- Trend history across runs, Slack alerts, and uploading the HTML scorecard as a run artifact (that needs
  `actions/upload-artifact`, a new Action).
- Retry, idempotency and a dead-letter queue on the CRM merge call (Build 3, as in Build 2).
- New tools or dependencies.

## Design

### 1. Completeness (`dq_checks.completeness`)

A new shared check, next to `null_rate`, because it is a plain data-quality check over rows:

```python
def completeness(rows: Sequence[Row], columns: Sequence[str], *, min_rate: float) -> CheckResult
```

- Name `completeness`. `observed` is the rate, `threshold` is `min_rate`, and it passes when
  `rate >= min_rate`.
- Detail: `"2020 of 2080 rows have all 6 fields"`.
- No rows: fails, observed 0.0, detail `"no rows to check"`. No columns: fails, observed 0.0, detail
  `"no columns to check"`.
- A value counts as filled unless it is `None` or `""`, as in `null_rate`. So `0` is filled.

### 2. Duplicate rates (`dedupe.duplicate_rates`)

One function turns a dedupe `Result` into the two rate checks, so dedupe runs once:

```python
def duplicate_rates(result: Result, live: int, *, max_rate: float) -> tuple[dq.CheckResult, dq.CheckResult]
```

- `live` is the number of live accounts the result came from.
- First result: name `duplicate_rate`, rate = all matches / `live`, detail
  `"80 duplicates in 2080 live accounts"`.
- Second result: name `duplicate_rate:if_safe_merges_applied`. Rate = `needs_review` matches / (`live` minus safe
  matches), because each safe merge removes one live account and the `needs_review` ones stay. Detail
  `"26 duplicates in 2026 live accounts if the 54 safe merges are approved (projected)"`.
- Both pass when `rate <= max_rate`. A zero denominator fails, observed 1.0, detail `"no live accounts"`.

### 3. The audit step and the scorecard

In `scripts/demo.py`:

- `dq_suite(tables, dupes)` takes the dedupe result as a new argument. It puts three rows first:
  `completeness` on live accounts (`MIN_COMPLETE = 0.98`) and the two duplicate rates
  (`MAX_DUPLICATE_RATE = 0.01`). The six existing checks follow, unchanged.
- `step_audit` runs `dedupe.find_duplicates` once on the loaded accounts and passes the result to
  `dq_suite`. For the clean run it does the same on the clean accounts.
- `found_vs_planted(report, tables, key, dupes)` gains three comparisons:
  - `completeness`: incomplete = live - round(observed × live), must equal `len(key["missing_owner"])`.
  - `duplicates`: `dedupe.score(dupes, key["duplicate_accounts"])` must pass (it prints what is missing or
    extra).
  - `duplicate_rate:if_safe_merges_applied`: the `needs_review` match count must equal the number of
    `key["duplicate_accounts"]` entries ending in `:subsidiary`.
- The step prints the same lines as today, with the three new rows in the check list.

`dq_checks.SuiteReport` gains `to_markdown()`:

```text
## Revenue data quality

Checks failed

| Check | Result | Observed | Threshold | Detail |
| --- | --- | --- | --- | --- |
| completeness | FAIL | 0.971154 | 0.98 | 2020 of 2080 rows have all 6 fields |
```

Each cell is escaped: `\` becomes `\\`, `|` becomes `\|`, and a newline becomes a space, because `detail`
can carry data. An empty suite gives the heading, `Checks failed`, and the header row only.

The audit step writes `out/scorecard.md` as one line and then `report.to_markdown()`. The line reads
`Audit result (seed <n>): found exactly the planted problems, and clean data passes every check.` or
`Audit result (seed <n>): FAILED: <the mismatches>`, where the mismatches are `found_vs_planted`'s list,
followed by `clean data fails a check` when the clean run fails. (The planted suite always has failing
checks, so a planted suite that passes shows up as mismatches.) That way a good run does not look broken just because the planted
checks say `FAIL`.

### 4. A seed for the audit

`scripts/demo.py` gains `--seed` (an int, default `sample_data.SEED`). Only the audit step uses it, for both
the planted and the clean data. The Makefile's `audit` target passes `$(AUDIT_ARGS)` through, so the
workflow can run `make audit AUDIT_ARGS="--seed 20261130"`. Tried by hand on 30 seeds (20261101 to
20261130) and, after the council, on every dated seed from 20261129 to 20281127 (730 seeds, 2,000
accounts): the answer-key comparisons, the exact duplicate match and the clean run held on every one. The
suite keeps a 4-seed test.

### 5. Scheduled audit (`.github/workflows/audit.yml`)

```yaml
name: audit
on:
  schedule:
    - cron: "17 14 * * *"  # 06:17 Pacific in winter, 07:17 in summer
  workflow_dispatch:
permissions:
  contents: read
jobs:
  audit:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0
        with:
          python-version: "3.13"
      - name: Audit fresh sample data (today's date is the seed)
        run: make audit PY=python AUDIT_ARGS="--seed $(date -u +%Y%m%d)"
      - name: Put the scorecard on the run's summary page
        if: always()
        run: cat out/scorecard.md >> "$GITHUB_STEP_SUMMARY" || echo "No scorecard: the audit stopped before writing it." >> "$GITHUB_STEP_SUMMARY"
```

- Same Action commits as `ci.yml`. A test checks they stay the same.
- It installs nothing and needs no engine. The audit step imports only the standard library and this
  repo's packages. To make that true, `scripts/demo.py` imports `engine_link` (which imports `gtm`) inside
  `step_engine` instead of at the top of the file.
- `setup-python` stays so the Python version is fixed, not whatever the runner image has.
- Schedules run only from the default branch (`main`), so the job starts after this PR merges.
- Cost: about one Actions minute a day, from the private repo's minutes. The job stops after 10 minutes.

### 6. Guarded merges

`dedupe` gains, following Build 2's CRM sync:

```python
POLICY = guard.Policy(reads={}, writes={"crm": frozenset({"merge_accounts"})})

class MockCRM:
    records: list[dict[str, Any]]
    def merge_accounts(self, action: guard.Action, body: Mapping[str, Any]) -> bool  # appends body, True

def sync(result: Result, merge: Callable[[guard.Action, Mapping[str, Any]], bool]) -> dict[str, str]
def merge_plan(result: Result, crm: Mapping[str, str]) -> dict[str, Any]
```

- `sync` sends one write per `safe` match and returns `{duplicate_id: outcome}`.
- Each write is `guard.Action("crm", "merge_accounts", "POST",
  "https://crm.test/v1/accounts/<survivor_id, URL-quoted>/merges", ("duplicate_id", "survivor_id", "kind"))`
  with body `{"duplicate_id", "survivor_id", "kind"}`: ids only.
- Outcomes: `written` (the call returned true), `failed` (the CRM returned false), `refused` (a
  `GuardRefused`). The run goes on after each. Any other error stops the run with no merge plan written, so
  a broken CRM is never reported as a clean refusal.
- `merge_plan` adds `"crm"` to each match: one of the outcomes, or `not_sent` (every `needs_review` match).
  It adds `"crm_sync": {"written": n, "refused": n, "failed": n, "not_sent": n}`. It keeps `applied: false`, because no
  step here changes the warehouse.
- `MockCRM` and the sync loop copy Build 2's shape. A `shortcut:` comment says to share one CRM client once
  Build 3 adds typed clients.

The demo's dedupe step wraps `MockCRM().merge_accounts` with
`guard.guarded(dedupe.POLICY, audit=audit)` and no `approve` function. It proves: nothing written, every
safe match refused, the mock CRM empty, and exactly one audit record per safe match, each a deny under GG6.
It prints one new line, `dedupe: 54 safe merges sent to the CRM: 0 written, 54 refused without a person's
yes`, and, when a proof breaks, `dedupe: a merge reached the CRM or was not audited as refused: NO`.

### 7. README

`builds/01_revenue_data/README.md` covers the README contract (Problem, item 4). "How to run" covers
`make audit`, `make demo` and `--only dedupe`, and says the real mode (a live CRM and warehouse) is not
built yet. "Why this and not X" covers: code for the checks; a native CRM duplicate rule and required fields
(what a team would also turn on, but they cannot be tested in CI here); GitHub Actions over n8n for the
schedule; a rule, not a model, because the checks have exact answers. The connection to the engine is
`engine_link`, keyed by `segment_id`.

## Alternatives considered

| Option | Why not |
| --- | --- |
| No schedule | The plan asks for scheduled audits, and the seed makes each run test new data. |
| Add `schedule:` to `ci.yml` | It would run the 3-version matrix and the engine checkout every day, with the token, and would not write the scorecard to the summary. |
| n8n for the schedule, like Build 2 | n8n is an exported file only and never runs, so the audit would never run. |
| Upload the HTML scorecard as a run artifact | Needs `actions/upload-artifact`, a new Action to approve and pin. The summary page shows the same table. |
| Install the engine in the audit job | Puts the engine token in a scheduled job. Moving one import is smaller and keeps the secret out. |
| Re-run dedupe on a merged copy for the "after" rate | Gives the same number as the formula in Design 2, with more code. |
| Apply safe merges straight to the warehouse | A merge changes who owns revenue, so a person approves it in the CRM. The guard shows that line. |
| Completeness per field | One number is the metric the plan names. `null_rate:owner_id` already shows which field is missing. |

## Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| The scheduled job audits sample data, so it cannot see real data getting worse | Said in the README, in the workflow file and in a `shortcut:` comment. |
| A new seed exposes a dedupe or audit limit, and the job turns red | That is the job working. 30 seeds passed by hand; a red run names the mismatch on the summary page. |
| `detail` text breaks the Markdown table | Cells are escaped. A test puts `\|`, `\` and a newline in a detail. |
| The import move breaks the engine step or its test | `tests/test_demo.py` patches `warehouse.engine_link.read_engine` instead of `demo.engine_link`. CI still runs the engine step with the real engine. |
| The audit quietly starts to need the engine again | A test runs `--only audit` in a fresh Python with `gtm` blocked. |
| The failure email reaches nobody (it goes to whoever last edited the schedule line, which may be a bot account) | The run is still red in the Actions tab with the scorecard on its page. The README links the Actions tab and says to check there rather than wait for an email. |
| The Action commits drift between the two workflows | A test checks `audit.yml` uses the same commits as `ci.yml`. |
| `merge_plan(result)` callers break when it needs `crm` | The demo and `tests/test_dedupe.py` are updated in the same change. |
| A CRM error is counted as a refusal | Only `GuardRefused` is caught. A test shows any other error stops the run. |

## Implementation Plan

### Phases

1. Shared check and report: `dq_checks.completeness`, `SuiteReport.to_markdown`, their tests.
2. Dedupe: `duplicate_rates`, `POLICY`, `MockCRM`, `sync`, `merge_plan(result, crm)`, their tests, and the
   one `merge_plan` call in `scripts/demo.py`, so the suite stays green.
3. Demo: lazy `engine_link` import (and the test fix), `--seed`, `dq_suite` and `found_vs_planted`,
   `scorecard.md`, guarded merges in the dedupe step, demo tests, the Makefile.
4. Workflow and its test.
5. READMEs.

### Files

| File | Change |
| --- | --- |
| `packages/dq_checks/__init__.py` | Modify: `completeness`, `SuiteReport.to_markdown` |
| `builds/01_revenue_data/dedupe.py` | Modify: `duplicate_rates`, `POLICY`, `MockCRM`, `sync`, `merge_plan(result, crm)` |
| `scripts/demo.py` | Modify: docstring, lazy import, `--seed`, suite rows, answer-key checks, `scorecard.md`, guarded merges |
| `Makefile` | Modify: `audit` passes `$(AUDIT_ARGS)` |
| `.github/workflows/audit.yml` | Create |
| `builds/01_revenue_data/README.md` | Create |
| `builds/README.md`, `README.md` | Modify: link Build 1's README; mention `make audit` and the schedule |
| `tests/test_dq_checks.py`, `tests/test_dedupe.py`, `tests/test_demo.py` | Modify |
| `tests/test_audit_workflow.py` | Create: reads the workflow file as text (no YAML library) |

`shortcut:` comments: in `audit.yml` and `step_audit` (sample data, not a live warehouse), and in `dedupe.py`
(the copied CRM shape, and no retry or dead-letter queue until Build 3).

### Tests

- `completeness`: all filled; one `None`; one `""`; `0` counts as filled; no rows; no columns; the rate
  exactly at `min_rate` passes.
- `to_markdown`: heading, verdict, one row per result; `|`, `\` and a newline in `detail` escaped; an empty
  suite.
- `duplicate_rates`: planted sample gives 80 of 2,080 and 26 of 2,026; clean gives 0 and 0; zero live
  accounts fails both.
- `sync`: refused without an `approve` function (every audit record a GG6 deny); an `approve` that says yes
  writes each safe merge once; an `approve` that raises is a no; `needs_review` matches are never sent; the
  survivor id in the path is URL-quoted; a CRM error that is not a refusal propagates.
- `merge_plan`: each match carries `crm`; `crm_sync` counts; `applied: false`; still no names or domains.
- Demo: the full run at 200 accounts prints the new rows and the merge line; each new answer-key comparison
  fails with its own message when the key is wrong; the dedupe step fails if a merge is written or not
  audited; `--seed` changes the audit's data and still passes; `scorecard.md` starts with the audit result
  line with its seed; the engine refusal test patches `warehouse.engine_link.read_engine`; every stand-in for
  `sample_data.generate` in the tests takes the new `seed` argument. Expected at 200 accounts: completeness
  202 of 208, duplicates 8 of 208, after safe merges 2 of 202 (0.99%, which passes at this size), 6 safe
  merges refused.
- Audit without the engine: a subprocess runs `scripts/demo.py --only audit` with `gtm` blocked through
  `sys.modules` and `PYTHONPATH` set to the repo's source folders (CI runs pytest directly), and exits 0.
- Workflow: has `schedule` and `workflow_dispatch`; `contents: read` and no other permission; no `secrets.`;
  the same Action commits as `ci.yml`; `persist-credentials: false`; runs `make audit` with a date seed;
  writes `out/scorecard.md` to the summary with a fallback.

## EGM review summary

Draft 1 went through stages 5 to 9 with fresh reviewers, and draft 2 through stage 8 and a stage 9 re-check, using the pinned EGM reviewer files (`4693375`).
Reports: [reviews/01b-scorecard-and-audits/](reviews/01b-scorecard-and-audits/). Changes in draft 2:

- The daily job re-ran what CI already runs (zoom out, design critic). It now uses the date as the seed, so
  each run tests new planted data, and the Problem says so honestly.
- The engine import move broke `tests/test_demo.py` (the one Blocker, codebase review). The test fix and an
  "audit without the engine" test are in the plan.
- The summary page would say "Checks failed" on every good run. It now leads with the audit result line.
- `after_safe_merges` was dropped. The "after" rate comes from the dedupe result, and dedupe runs once.
  Duplicates are checked with the stricter `dedupe.score`.
- The merge plan records each match's CRM outcome, not just counts, and only guard refusals are caught.
- GitHub facts fixed: the failure email goes to whoever last edited the schedule; the 60-day pause applies
  only to public repos, so it was dropped. The cost line no longer says "free".
- Completeness uses `null_rate`'s rule for empty. "After" completeness was dropped. Formats, phases, a
  Create/Modify file list, the README contract and the missing terms were added.

Draft 3 closes the re-checks (`intermediate_zoom_out_report.md`, `readiness_recheck.md`):

- The seed does not change the counts, only which accounts carry the problems. The spec now says so, and the
  audit result line names the seed.
- The approval cites the plan's own words, and a risk row covers a failure email that reaches nobody.
- The code's choices are now in the spec: the `failed` outcome, the full CRM action, the result line when
  only clean data fails, the dedupe failure line, the 200-account values, and the test fixes. Phase 2 updates
  the demo's `merge_plan` call so the suite never goes red between phases.

The council (5 advisors, 5 reviewers, chairman) then renamed the "after" row to
`duplicate_rate:if_safe_merges_applied` with "(projected)" in its detail, since no merge is written; added the
4-seed test and the 730-seed hand sweep; and called the job a daily self-check, not a live-data monitor.
Before Build 3 points the audit at real data, the summary page needs a redaction or banned-name check, because
anyone with repo read access can read it.
