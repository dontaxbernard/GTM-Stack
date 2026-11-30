# gtm-stack

GTM Stack reads a company's CRM (HubSpot or Salesforce), changes nothing in it, and grades its data: how
complete the accounts are, how many look duplicated, and how many contacts and deals point at no account.
Around that it runs the rest of a go-to-market stack: signal-based outbound, reliable integrations, an AI
copilot with an eval gate, and inbound routing, alongside the GTM Engine, which decides what to test in
outreach and whether it won. Today the CRM import and its scorecard run on real data; the other builds run on
sample data until the sync release connects them.

Results, architecture and each build's metric: [OVERVIEW.md](OVERVIEW.md). Operating it day to day:
[docs/runbook.md](docs/runbook.md).

## Connect your CRM

Read-only: the connector declares reads only, so it cannot change anything in your CRM, and it never stores a
contact's email (only its SHA-256). Give it a token that can only read, too:

| CRM | Settings (environment variables) | Token needs |
| --- | --- | --- |
| HubSpot | `HUBSPOT_TOKEN` | A service key with only `crm.objects.companies.read`, `crm.objects.contacts.read`, `crm.objects.deals.read` |
| Salesforce | `SALESFORCE_INSTANCE_URL` (`https://<org>.my.salesforce.com`), then `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET` (an External Client App; signs in again on its own) or a ready `SALESFORCE_ACCESS_TOKEN` | An integration user with read-only access to Account, Contact and Opportunity |

```
make crm-import PY=python3 CRM=hubspot      # or CRM=salesforce; Python 3.11+ only, no `make setup` needed
```

It writes `out/crm/<crm>/warehouse.db` and the data-quality scorecard (`scorecard.md`, `.json`, `.html`).
`out/` holds your real data and is never committed. Step-by-step token setup is in the runbook.

To keep the warehouse current, schedule `make crm-sync PY=python3 CRM=hubspot` (hourly, say): it reads only what
changed since the last good run, marks deleted records once a day (it never removes a row), records every run and writes
`status.json` for a monitor. Add `MAPPING=crm-mapping.toml` to read your own fields, including the ones Clay
fills in the CRM, your deal stage names and your segments. See the runbook, sections 2b and 3b.

## Connect your own accounts

Connect Clay, Apollo, People Data Labs or ZoomInfo with your own account. Keys stay in your environment: only a
reference such as `env:GTM_ACME_APOLLO_KEY` is saved. Connect, test, turn on and disconnect are all
`make integrations ARGS="..."` commands; see [docs/integrations.md](docs/integrations.md). Inbound routing can
hold time on the reps' own Google or Outlook calendars, connected the same way: see
[docs/calendar.md](docs/calendar.md). The account copilot can answer with your own AI model (Claude, OpenAI,
Gemini, Azure OpenAI or self-hosted), turned on only after it passes the copilot's golden set: see
[docs/llm.md](docs/llm.md). Outbound email can go through your own Gmail, Outlook, SendGrid or Mailgun, previewing
only until you turn on drafts or live sends: see [docs/email.md](docs/email.md). The demo uses sample
enrichment, a sample calendar and the stand-in model, and sends no email.

## Run on sample data

```
make setup ENGINE_SRC=../gtm-platform   # venv, hash-checked pins, the engine at its pinned commit
make demo                               # every build end to end on sample data; exits 1 if any step is wrong
make test                               # ruff, mypy strict, Bandit, pip-audit (needs network), pytest, 100% coverage
make audit                              # data-quality audit and scorecard only (also runs daily in Actions)
make eval                               # the copilot's CI gate: golden set, prompt versions, lesson rules, drift
make copilot                            # the copilot answering three AE requests, with citations
make inbound                            # inbound: a day of inbound forms and emails routed with context packets
```

Without `ENGINE_SRC`, `make setup` installs the engine from GitHub at commit `8fc6f40`, which needs read
access to the engine repo.

Vendor-name gate: not yet configured. The `GTM_BANNED_DIGESTS` secret holds a placeholder until an email vendor
is onboarded, so every run is mock, and `GTM_SENDING_MODE=live` refuses to start until a real digest replaces it.
Live mode is only that claim for now: no code sends anything yet. pip-audit checks `requirements.txt` only, not
the engine, which is installed from git.

`make demo` writes everything to `out/` (not committed), including `out/scorecard.html`, the data-quality scorecard
(also as `.json` and `.md`). See [the data-quality README](src/gtm_stack/quality/README.md) for the metric and the
daily audit.

## What's here

Code lives in `src/gtm_stack/`, one folder per job: CRM connectors, enrichment, calendar booking, email sending,
the business's own AI model, scoring, the copilot, outbound, reliability and inbound, on a shared foundation (the
guard, the account model, data quality and evals). Each folder only uses the layers below it (plus a few listed
pairs), and a test enforces that. Every folder and the rules: [src/gtm_stack/README.md](src/gtm_stack/README.md).
The main ones:

| Path | What it does |
| --- | --- |
| `src/gtm_stack/crm` | Read-only HubSpot and Salesforce connectors: page through each CRM's API with retries, map companies, contacts and deals into the warehouse, and count every record as loaded or skipped with a reason |
| `src/gtm_stack/cli/crm_import.py` | `make crm-import`: a fresh warehouse from your CRM, then the data-quality scorecard |
| `src/gtm_stack/cli/crm_sync.py` | `make crm-sync`: keeps the warehouse current on a schedule (incremental, a daily full run that marks deleted records, run history, `status.json`) |
| `src/gtm_stack/data` | `sample_data`: one seeded generator for the 9 tables. Fictional `.test` companies, contact emails stored only as hashes. Plants known problems (4% duplicate accounts, 3% missing owners, orphan contacts, stale signals, a late billing feed) with an answer key. `warehouse`: ordered SQL migrations (SQLite, Postgres-compatible SQL) and a loader. `engine_link`: the engine link |
| `src/gtm_stack/quality` | Row counts, null rates, referential integrity, freshness, schema-valid rate, a suite report (JSON + HTML), and duplicate detection with guarded merges |
| `src/gtm_stack/core` | Fail-closed decisions for outside calls: reads on an allow-list pass, writes need a person's yes, anything unknown or broken is denied. Plus retry with backoff, idempotency keys and an on-disk dead-letter queue |
| `src/gtm_stack/evals` | Versioned golden sets, deterministic checks (schema, refusal, expected citations, precision, mentions), a pluggable judge (`MockJudge` by default, no keys), a CI regression gate against a committed baseline, and drift detection (rates in points, length in percent) |
| `src/gtm_stack/cli/demo.py` | `make demo`: proves the checks find exactly the planted problems, a clean run finds nothing, the engine link loads, the guard decides as expected, the copilot's eval gate, lesson checks and drift detection give the expected answers, and inbound routes inside its latency budget |

The 9 tables: `accounts`, `contacts`, `segments`, `signals`, `touches`, `opportunities`, `usage_daily`,
`billing`, `engine_link`. Modules add their own: `webhook_events` (reliability) and `inbound_leads` (inbound). Everything joins on `account_id`; engine campaigns join through `segment_id`.

## How this connects to the GTM Engine

The engine is a pinned dependency at commit `8fc6f40`, used the way a customer would use it. This repo reads
only the engine's own files (sealed plans and lessons) and checks them with the engine's own schema and seal
check. It never copies or writes engine files: a plan edited after it was sealed is refused, and nothing
partial is loaded. The guard (`core`) uses the same decision pattern as the engine's guard (deny beats ask beats
allow, fail closed, audit every decision) rebuilt for API calls; no engine code is copied.

The engine's own numbers (tests, coverage, guard rules, stress trials) are in [OVERVIEW.md](OVERVIEW.md).

## Rules this repo keeps

Vendor-neutral names for outreach (campaign, arm, sequence, company). No real company data in the repo, ever. Standard library only
in `src/` unless a dependency is approved. 100% line + branch coverage with tests for every refusal path.

## License

Proprietary. All rights reserved: see [LICENSE](LICENSE). The repository being public grants no right to use,
copy, modify or distribute it.
