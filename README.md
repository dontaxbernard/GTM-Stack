# gtm-stack

The stack around the GTM Engine. The engine decides what to test and whether it won. This repo holds the
systems around it: who to test on, where the data lives, how integrations stay reliable, how AI output is
evaluated, and how inbound closes the loop. Everything runs on generated sample data with no API keys.

> Status: Builds 1 to 4 merged; Build 5 (inbound qualification and routing) in review. Builds land one
> pull request at a time (see `builds/`).

## Run it

```
make setup ENGINE_SRC=../gtm-platform   # venv, hash-checked pins, the engine at its pinned commit
make demo                               # end to end on sample data; exits 1 if any step is wrong
make test                               # ruff, mypy strict, Bandit, pip-audit (needs network), pytest, 100% coverage
make audit                              # data-quality audit and scorecard only (also runs daily in Actions)
make eval                               # Build 4's CI gate: golden set, prompt versions, lesson rules, drift
make copilot                            # Build 4's copilot answering three AE requests, with citations
make inbound                            # Build 5: a day of inbound forms and emails routed with context packets
```

Without `ENGINE_SRC`, `make setup` installs the engine from GitHub at commit `70bbce4`, which needs read
access to the engine repo.

Vendor-name gate: not yet configured. The `GTM_BANNED_DIGESTS` secret holds a placeholder until an email vendor
is onboarded, so every run is mock, and `GTM_SENDING_MODE=live` refuses to start until a real digest replaces it.
Live mode is only that claim for now: no code sends anything yet. pip-audit checks `requirements.txt` only, not
the engine, which is installed from git.

The demo writes everything to `out/` (not committed), including `out/scorecard.html`, the data-quality scorecard
(also as `.json` and `.md`). See [Build 1's README](builds/01_revenue_data/README.md) for the metric and the
daily audit.

## What's here

| Path | What it does |
| --- | --- |
| `packages/sample_data` | One seeded generator for the 9 tables. Fictional `.test` companies, contact emails stored only as hashes. Plants known problems (4% duplicate accounts, 3% missing owners, orphan contacts, stale signals, a late billing feed) with an answer key |
| `packages/warehouse` | Ordered SQL migrations (SQLite for the demo, Postgres-compatible SQL), a loader, and the engine link |
| `packages/dq_checks` | Row counts, null rates, referential integrity, freshness, schema-valid rate, and a suite report (JSON + HTML) |
| `packages/gtm_guard` | Fail-closed decisions for outside calls: reads on an allow-list pass, writes need a person's yes, anything unknown or broken is denied. Plus retry with backoff, idempotency keys and an on-disk dead-letter queue |
| `packages/eval_harness` | Versioned golden sets, deterministic checks (schema, refusal, expected citations, precision, mentions), a pluggable judge (`MockJudge` by default, no keys), a CI regression gate against a committed baseline, and drift detection (rates in points, length in percent) |
| `scripts/demo.py` | The demo: proves the checks find exactly the planted problems, a clean run finds nothing, the engine link loads, the guard decides as expected, Build 4's eval gate, lesson checks and drift detection give the expected answers, and Build 5 routes inbound inside its latency budget |

The 9 tables: `accounts`, `contacts`, `segments`, `signals`, `touches`, `opportunities`, `usage_daily`,
`billing`, `engine_link`. Builds add their own: `webhook_events` (Build 3) and `inbound_leads` (Build 5). Everything joins on `account_id`; engine campaigns join through `segment_id`.

## How this connects to the GTM Engine

The engine is a pinned dependency at commit `70bbce4`, used the way a customer would use it. This repo reads
only the engine's own files (sealed plans and lessons) and checks them with the engine's own schema and seal
check. It never copies or writes engine files: a plan edited after it was sealed is refused, and nothing
partial is loaded. `gtm_guard` uses the same decision pattern as the engine's guard (deny beats ask beats
allow, fail closed, audit every decision) rebuilt for API calls; no engine code is copied.

Engine facts, as checked against the engine repo:

- Sealed, pre-registered tests with minimums of 300/500/1,000 delivered per arm for low/medium/high
  confidence (80/90/95% chance to beat; Beta(1,1) prior, 40,000 seeded draws).
- Lessons promote at 2+ companies for a segment lesson, 3+ for a universal one.
- A fail-closed guard with 14 rules (G1-G14).
- 1,170 tests; 100% line + branch coverage on the engine package.
- ~230 scenarios across two stress trials.
- A live read-only run against a real sending tool (0 files saved, 0 key hits), retested and passed with the
  assistant's auto mode off.
- Every change reviewed by an independent AI panel before merge.
- The engine makes no AI model calls: promotion and the weekly loop are deterministic.

## Rules this repo keeps

Vendor-neutral names (campaign, arm, sequence, company). No real company data, ever. Standard library only
in `packages/` unless a dependency is approved. 100% line + branch coverage with tests for every refusal path.
