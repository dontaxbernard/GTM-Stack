# Revenue data layer and data quality

A demo on generated data (no real companies, no keys). It loads a mock CRM's accounts into a SQLite
warehouse, finds missing fields and duplicate accounts, and proposes merges that a person must approve.

**Primary metric: CRM completeness % and duplicate rate, on live accounts** (accounts not already merged).
On the 2,000-account sample (`make audit` prints both):

| Measure | Now | Projected, if the 54 safe merges are approved | Target |
| --- | --- | --- | --- |
| Completeness (all 6 CRM fields filled) | 97.1% (2,020 of 2,080) | not measured | at least 98% |
| Duplicate rate | 3.8% (80 of 2,080) | 1.3% (26 of 2,026) | at most 1% |

The projected row is worked out from the merge plan; no merge has been written. Both miss their targets on
purpose: the sample plants 60 accounts with no owner and 80 duplicates, and 26 of
those duplicates need a person to decide. On clean sample data both meet their targets.

On a held-out answer key written independently of the detector (`fixtures/quality/dedupe-heldout-v1.json`:
110 accounts, 34 duplicates, 12 lookalike traps), it finds 31 of 34 (91%) with 0 false merges. One trap, two
companies with one name, is flagged for review. The 3 it misses are one company on a second domain whose name also
differs there (a variant such as "Food Co", or a "GmbH" kept by design).

## The problem

Sales, CS and finance can only use the CRM if they trust it. Two things break that trust: accounts with
missing fields (an account with no owner is work nobody picks up) and duplicate accounts (two reps work one
company, and its revenue is split across two records).

**Internal customer:** sales, CS and finance.

## How it works

```text
sample data (planted problems + answer key)
  -> warehouse (SQLite, 9 tables)
  -> audit: completeness, duplicate rates, 6 more checks -> scorecard (HTML, JSON, Markdown)
            and a check that it found exactly the planted problems, and nothing in clean data
  -> dedupe: group by base domain -> safe merges (same name, ignoring case, punctuation and a missing legal form) and needs-review (different name or legal form)
           then by name across domains and for records with no domain -> needs-review only
           -> each safe merge sent to the CRM through core (refused without a person's yes)
           -> out/merge_plan.json (applied: false)
```

The specs: [duplicate detection](../../../docs/designs/01-duplicate-detection.md) and
[scorecard, scheduled audits and guarded merges](../../../docs/designs/01b-scorecard-and-audits.md).

- **Merges never delete.** A merged account keeps a `merged_into` pointer to its survivor.
- **Merges need a person.** A merge is a declared write in `core` (the guard). The demo never says yes for a person,
  so every merge is refused and audited, and nothing reaches the CRM.
- **The scheduled audit is a daily self-check, not a live-data monitor.** [`.github/workflows/audit.yml`](../../../.github/workflows/audit.yml) runs every day
  at 14:17 UTC (06:17 Pacific in winter) and can be started by hand from the Actions tab. It uses the date
  as the seed. A new seed puts the planted problems on different accounts (the counts stay the same), so
  each run checks the audit finds the right accounts. It needs no secrets and installs nothing, and it runs
  only from `main`. The scorecard appears on the run's summary page.
- **Seeing a failure.** A failed run is red on the repo's
  [Actions tab](https://github.com/dontaxbernard/GTM-Stack/actions/workflows/audit.yml). GitHub may also
  email the GitHub user whose commit last changed the schedule line, but that commit may not belong to a
  GitHub user, so check the Actions tab rather than waiting for an email.

## Run it

```
make audit
make audit AUDIT_ARGS="--seed 20261130"
make demo
make test
```

`make audit` writes the data-quality audit and scorecard (`out/scorecard.html`, `.json`, `.md`); with `--seed` it does
the same on other planted data. `make demo` runs every step, including dedupe and the guarded merges.
`make test` runs ruff, mypy strict, pytest with 100% line + branch coverage.

Real mode does not exist yet: the CRM is a mock, and the audit reads generated data. Pointing it at a real
warehouse comes with reliability's integrations.

## Why this and not X

| Step | Choice | Why not the others |
| --- | --- | --- |
| Checks and dedupe | Python | They must be versioned, unit-tested and covered at 100%, and checked against known answers. |
| Duplicate rules and required fields | Not the CRM's own settings | There is no real CRM here, and those settings cannot be tested in CI. A team would still turn them on in a real CRM. |
| Schedule | GitHub Actions | It already runs CI. n8n is an exported file only in this repo and never runs, so the audit would never run. |
| Matching and checks | Rules, not a model | Each check has an exact answer, and a person can read the rule. |
| Merges | Through `core` (the guard), never applied directly | A merge moves revenue between records, so a person approves it, and every decision is audited. |

## What this proves, and what it doesn't

It proves the audit finds exactly the planted problems, on the default seed and on new accounts each day (all
730 dates through November 2028 were checked once by hand), and
finds nothing in clean data. It proves no merge is written without a person. It does not prove anything about
real CRM data: the data is generated, and the targets (98% and 1%) are this build's choice.

## What I learned

A daily run on the same seed would only repeat what CI already checks on every push. Changing the seed each
day is the one-line change that makes the schedule test something new: the same number of problems, on
different accounts.

## How this connects to the GTM Engine

The engine runs sealed A/B tests on outreach. The `engine` demo step reads its sealed plans and lessons into
the warehouse's `engine_link` table, read-only and through the engine's own seal check, so a tampered plan is
refused. Each row is keyed by `segment_id`, the same key as the warehouse's `segments` table, so a test's
verdict can be joined to the accounts it was about.
