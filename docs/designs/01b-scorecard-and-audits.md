# Build 1, part 2: data-quality scorecard, scheduled audits and guarded merges

Status: draft 1, for EGM review. Governed by Ponytail (DietrichGebert/ponytail at `ebd8654`, full mode):
build the smallest change that fully solves the problem. Every known limit is named in a code comment of the
form `shortcut: <the limit>, <when to upgrade>`.

The owner's plan lists Build 1 as: a mock CRM and SQLite warehouse with the 9-table model, identity
resolution, dedupe with merge guardrails, a DQ scorecard (HTML), scheduled audits via GitHub Actions, and a
read-only `engine_link` load through the engine's own seal check. PR 1 shipped the warehouse, the 9 tables
and `engine_link` (a tampered plan is refused: `tests/test_warehouse.py`). PR 2 shipped dedupe
([01-duplicate-detection.md](01-duplicate-detection.md)). This spec covers what is left.

## Words used here

- **Live account**: an `accounts` row whose `merged_into` is empty. Merged rows are kept (merges never
  delete) but are not counted.
- **Complete account**: a live account where all six CRM fields are filled: `domain`, `name`, `segment_id`,
  `region`, `employees`, `owner_id`. Filled means not null and not blank text.
- **Duplicate**: a live account that `dedupe.find_duplicates` matches to a survivor. A match is `safe` (same
  name) or `needs_review` (a different name on the same base domain, which may be a separate company).
- **`gtm_guard`**: the shared fail-closed check for every outside call. A declared write (rule GG6) runs
  only after a person says yes; with no person to ask it is refused. Every decision is audited.
- **Scorecard**: `out/scorecard.html` (and, new here, `out/scorecard.md`), written by the `audit` demo step.

## Problem

Sales, CS and finance need to trust the CRM before they use it. Two things break that trust: accounts with
missing fields (an account with no owner is work nobody picks up) and duplicate accounts (two reps work one
company, and revenue is split across two records).

What exists today:

1. `out/scorecard.html` is a raw table of six checks. It does not show Build 1's metric, so a reader cannot
   tell how complete the CRM is or how many duplicates it holds.
2. Nothing runs the audit on a schedule. A check that silently stops working goes unnoticed until someone
   runs `make demo` by hand.
3. `dedupe` writes a merge plan but never sends a merge to the CRM, so the "merge guardrail" in the plan
   (CRM writes go through `gtm_guard`) is not shown.
4. `builds/01_revenue_data/` has no README, which every build must have (the plan's README contract).

## Primary metric

**CRM completeness % and duplicate rate** (the plan names both for Build 1), measured on live accounts.

On the 2,000-account sample (2,080 rows, because 80 planted duplicates are added):

| | Now | After the 54 safe merges | Target |
| --- | --- | --- | --- |
| Completeness | 97.1% (2,020 of 2,080) | 97.0% (1,966 of 2,026) | at least 98% |
| Duplicate rate | 3.8% (80 of 2,080) | 1.3% (26 of 2,026) | at most 1% |

Both miss their targets on the planted data, on purpose: 60 accounts have no owner and 26 duplicates need a
person to decide. On clean data both are 100% and 0%. "After" is computed on a copy of the accounts, never on
the warehouse.

## Goals

1. The scorecard leads with the metric: completeness, duplicate rate, and duplicate rate after the safe
   merges, each with its target, before the six existing checks.
2. The audit proves each new number against the answer key: incomplete accounts equal `missing_owner`,
   duplicates equal `duplicate_accounts`, and duplicates left after the safe merges equal the planted
   `subsidiary` entries. On clean data every row passes.
3. A GitHub Actions workflow runs the audit every day and on demand. It writes the scorecard into the run's
   summary page. A red run notifies the repo owner by GitHub's normal email.
4. The audit workflow has read-only repo access, no secrets and no new Actions.
5. Each safe merge is sent to a mock CRM through `gtm_guard` as a declared write. With no person's yes,
   every one is refused and audited, and nothing is written. The merge plan records the counts and stays
   `applied: false`.
6. `builds/01_revenue_data/README.md` follows the README contract.
7. `make test` stays at 100% line and branch coverage with negative tests, ruff and mypy strict.

## Non-goals

- Applying merges or filling missing owners. A person does both; Build 2 already routes unowned leads by
  round robin.
- Sending `needs_review` matches to the CRM. They need a person's judgment first, so they stay in the plan.
- Auditing a live CRM. The audit runs on the seeded sample. A red scheduled run therefore means a check
  broke, not that data got worse. Named as a shortcut; a real warehouse source lands with Build 3.
- Trend history across runs, Slack or email alerts beyond GitHub's own failure email, uploading the
  scorecard as a run artifact (that needs `actions/upload-artifact`, a new Action).
- Retry, idempotency and a dead-letter queue on the CRM merge call (Build 3, as in Build 2).
- New tools or dependencies.

## Design

### 1. Completeness (`dq_checks.completeness`)

A new shared check, because Builds 2 and 5 will measure completeness too:

```python
def completeness(rows: Sequence[Row], columns: Sequence[str], *, min_rate: float) -> CheckResult
```

Rate = rows with every column filled / all rows. Name `completeness`. Detail: `"2020 of 2080 rows have all
6 fields (domain, name, ...)"`. No rows, or no columns: fails with `"no rows to check"` / `"no columns to
check"`, like `null_rate`. Filled means not `None` and, for text, not blank after `strip()`.

### 2. Duplicate rate (`dedupe.duplicate_rate`, `dedupe.after_safe_merges`)

```python
def duplicate_rate(accounts, *, max_rate: float, name: str = "duplicate_rate") -> dq.CheckResult
def after_safe_merges(accounts, result: Result) -> list[dict[str, Any]]
```

`duplicate_rate` runs `find_duplicates` and divides the matches by the live accounts. No live accounts:
fails with `"no live accounts"`. `after_safe_merges` returns copies of the rows with `merged_into` set to the
survivor for each `safe` match, so the input is never changed. The "after" row is
`duplicate_rate(after_safe_merges(accounts, result), name="duplicate_rate:after_safe_merges")`.

### 3. The audit suite and the scorecard

`scripts/demo.py`'s `dq_suite` gains the three rows, first: `completeness` on live accounts (min 0.98),
`duplicate_rate` (max 0.01) and `duplicate_rate:after_safe_merges` (max 0.01). `found_vs_planted` gains the
three answer-key comparisons in Goal 2.

`dq_checks.SuiteReport` gains `to_markdown()`: a heading, the verdict line and a Markdown table of the same
columns as `to_html()`. Values are escaped for Markdown table cells (`|` and newlines), because `detail` can
carry data. The audit step writes `out/scorecard.md` next to the HTML and JSON.

### 4. Scheduled audit (`.github/workflows/audit.yml`)

```yaml
name: audit
on:
  schedule:
    - cron: "0 14 * * *"  # 06:00 Pacific (standard time), before the sales day
  workflow_dispatch:
permissions:
  contents: read
jobs:
  audit:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@<same SHA as ci.yml> # v7.0.1
        with:
          persist-credentials: false
      - uses: actions/setup-python@<same SHA as ci.yml> # v7.1.0
        with:
          python-version: "3.13"
      - name: Audit the warehouse and write the scorecard
        run: make audit PY=python
      - name: Put the scorecard on the run's summary page
        if: always()
        run: cat out/scorecard.md >> "$GITHUB_STEP_SUMMARY"
```

The audit uses only the standard library and this repo's packages, so it installs nothing and needs no
engine checkout or token. To make that true, `scripts/demo.py` imports `engine_link` (which imports the
engine) inside `step_engine` instead of at the top. `make audit` exits non-zero when a planted problem is
missed or clean data fails a check; that red run is the alert. GitHub schedules only run from the default
branch and are paused after 60 days with no repo activity; both are noted in the README.

### 5. Guarded merges

`dedupe` gains, mirroring Build 2's CRM sync:

```python
POLICY = guard.Policy(reads={}, writes={"crm": frozenset({"merge_accounts"})})

class MockCRM:            # records what would be written
    def merge_accounts(self, action: guard.Action, body: Mapping[str, Any]) -> bool

@dataclass(frozen=True)
class Synced: written: int; refused: int

def sync(result: Result, merge: Callable[[guard.Action, Mapping[str, Any]], bool]) -> Synced
```

`sync` sends one write per `safe` match: `Action("crm", "merge_accounts", "POST",
f"https://crm.test/v1/accounts/{quote(survivor_id, safe='')}/merges", ("duplicate_id", "survivor_id",
"kind"))`, body `{duplicate_id, survivor_id, kind}`. A `GuardRefused` is counted and the run goes on.
`merge_plan(result, synced)` adds `"crm_sync": {"written", "refused"}` and keeps `applied: false`.

The demo's dedupe step wraps `MockCRM().merge_accounts` with `guard.guarded(dedupe.POLICY, audit=audit)` and
no approver, then proves: written 0, refused equals the safe matches, the mock CRM is empty, and every CRM
audit record is a deny under GG6.

### 6. README

`builds/01_revenue_data/README.md`: business problem, internal customer (sales, CS, finance), a text flow
diagram, how to run (`make audit`, `make demo`, `--only dedupe`), the metric table above, "Why this and not
X" (code vs. a native CRM duplicate rule vs. a scheduled n8n job vs. Actions), what was learned, and how it
connects to the engine (`engine_link`, keyed by `segment_id`).

## Alternatives considered

| Option | Why not |
| --- | --- |
| The CRM's own duplicate rules and field-required settings | No real CRM here (mock only), and they cannot be tested in CI. Noted in the README as what a team would also turn on. |
| n8n for the schedule, like Build 2 | n8n is an exported file only and never runs, so the audit would never actually run. Actions is already the CI and runs for free on this repo. |
| Upload the HTML scorecard as a run artifact | Needs `actions/upload-artifact`, a new Action to approve and pin. The summary page shows the same table with nothing new. |
| Install the engine in the audit job | Needs the engine token in a scheduled job. Moving one import is smaller and keeps the secret out. |
| Completeness per field | One number is the metric the plan asks for. `null_rate:owner_id` already shows the field that is missing. |

## Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| The scheduled job audits sample data, so it cannot see real data getting worse | Stated in the README, the workflow comment and a `shortcut:` comment. |
| `detail` text breaks the Markdown table | Cells are escaped; a test puts `|` and a newline in a detail. |
| The schedule silently stops (60 days without repo activity) | Noted in the README with the one-click fix (Actions tab, Enable workflow). |
| A GitHub Actions minute cost on a private repo | About one minute a day; the job has a 10-minute timeout. |
| Moving the `engine_link` import breaks the engine step | The engine step and its refusal test still run in CI with the real engine. |

## Implementation Plan

### Files

- `packages/dq_checks/__init__.py`: `completeness`, `SuiteReport.to_markdown`.
- `builds/01_revenue_data/dedupe.py`: `duplicate_rate`, `after_safe_merges`, `POLICY`, `MockCRM`, `Synced`,
  `sync`, `merge_plan(result, synced)`.
- `scripts/demo.py`: lazy `engine_link` import, three new suite rows, three answer-key comparisons,
  `scorecard.md`, guarded merges in the dedupe step.
- `.github/workflows/audit.yml`: new.
- `builds/01_revenue_data/README.md`: new. `builds/README.md`: link it.
- Tests: `tests/test_dq_checks.py`, `tests/test_dedupe.py`, `tests/test_demo.py`, and a new
  `tests/test_audit_workflow.py` that reads the workflow as text.

### Tests

- `completeness`: all filled, one blank text, one `None`, whitespace-only text, zero (an int) counts as
  filled, no rows, no columns, the threshold edge.
- `to_markdown`: verdict line, one row per result, `|` and newline in `detail` escaped, empty suite.
- `duplicate_rate`: planted sample gives 80 of 2,080; clean gives 0; merged rows are not counted; no live
  accounts fails; custom `name`.
- `after_safe_merges`: input unchanged; only `safe` matches get `merged_into`; the re-run finds exactly the
  planted `subsidiary` entries.
- `sync`: refused without an approver (all audited as GG6 deny); an approver's yes writes each safe merge
  once; a broken approver is a no; `needs_review` matches are never sent; the account id in the path is
  URL-quoted.
- `merge_plan`: carries `crm_sync` and `applied: false`, and still holds no names or domains.
- Demo: the full run prints the new lines; each new answer-key comparison fails its own way when the key is
  wrong; the dedupe step fails if a merge is written or not audited; `--only audit` runs with `gtm`
  unimportable.
- Workflow: has `schedule` and `workflow_dispatch`, `contents: read` and no other permission, no
  `secrets.` reference, the same Action SHAs as `ci.yml`, `persist-credentials: false`, runs `make audit`,
  and writes `out/scorecard.md` to the summary.
