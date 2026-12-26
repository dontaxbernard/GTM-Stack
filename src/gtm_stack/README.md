# GTM Stack modules

Each folder does one job. Code only uses the layers below its own, so a change in one folder can't quietly
reach into another. `tests/repo/test_module_rules.py` fails the build when a rule is broken.

| Layer | Folders | What lives there |
| --- | --- | --- |
| 1 | `core`, `data`, `quality`, `evals` | Foundation: the fail-closed guard and the one HTTP client, the 9-table account model and sample data, data-quality checks and duplicate detection, the eval harness |
| 2 | `crm`, `crm_writeback`, `connections`, `enrichment`, `calendar_booking`, `email_sending`, `ai_model` | Connectors: read-only CRMs, gated CRM write-back, and the business's own enrichment, calendars, email and AI model |
| 3 | `scoring`, `copilot` | Brains: fit and timing scores, the account copilot with its golden set and model gate |
| 4 | `outbound`, `reliability`, `inbound`, `revenue` | Workflows: signal-based outbound, bringing in billing and email-platform data, inbound qualification and routing, the missed revenue list, the slipping customers and winning them back |
| 5 | `cli` | The commands a person runs, listed under [Commands](#commands) |

## The rules

1. A module may import any module in a lower layer.
2. Inside a layer, only these imports are allowed: `quality` uses `core`; `evals` uses `quality`; the four
   bring-your-own connectors and `crm_writeback` use `connections`, their shared connect, test, turn on or off and
   disconnect; `crm_writeback` also uses `crm` for its field-name rules.
3. Workflows never import each other. Shared logic moves down a layer (for example, both outbound and inbound
   score with `scoring` and enrich with `enrichment`).
4. A new folder must be added to a layer in the rules test before anything can import it. The planned web app
   joins layer 5 as `web`, beside `cli`; neither imports the other, so logic both need moves down a layer.
5. The old `builds/` and `packages/` folders are gone for good; the rules test fails if either comes back.

## Folders

| Folder | What it does | Read more |
| --- | --- | --- |
| `core` | The guard (`Policy`, `guarded`, audit), retry with backoff, idempotency keys, the dead-letter queue, the one HTTP client, webhook signatures, the vendor gate | |
| `data` | `warehouse` (schema and migrations), `sample_data` (planted problems with an answer key), `engine_link`, `lifecycle` (backup, restore, erase one person, offboarding receipts) | |
| `quality` | `checks` (data-quality checks and the scorecard), `dedupe` (duplicate detection and guarded merges), `review_lists` (the proposed merges and records to fix, as CSV), `new_problems` (what is new since the last check) | [README](quality/README.md) |
| `evals` | Golden sets, rubric scoring, the regression gate, drift | |
| `crm` | HubSpot, Salesforce and CSV files, read-only, into the warehouse; scheduled sync and field mapping | [runbook](../../docs/runbook.md) |
| `crm_writeback` | Scores, owners and enrichment back into HubSpot or Salesforce: off until turned on, previewed, allow-listed, journaled and undoable. Also the monthly cleanup: messy fields (`tidy`) and merges, saved before and after; and loading a CSV file (`load`) | [design](../../docs/designs/09-crm-writeback.md), [cleanup](../../docs/designs/16-crm-cleanup.md) |
| `connections` | Connect, test, turn on or off and disconnect the business's own accounts | |
| `enrichment` | Clay, Apollo, People Data Labs, ZoomInfo as a waterfall, plus the mock used on sample data | |
| `calendar_booking` | Holds on the reps' own Google or Outlook calendars | |
| `email_sending` | Gmail, Outlook, SendGrid, Mailgun; preview-only by default | |
| `ai_model` | The business's own Claude, OpenAI, Gemini, Azure OpenAI or self-hosted model | [docs](../../docs/llm.md) |
| `scoring` | Fit and timing points from firmographics | |
| `copilot` | Account research with citations, prompts, golden set, and `model_gate` for the business's own model | [README](copilot/README.md) |
| `outbound` | Fresh signals into leads with an owner and a checked sequence; `by_hand` (LinkedIn and calls a person does) and `metrics` (counts per test version); `buy_gate` (which leads are real enough to pay to look up); `triggers` (which companies to contact first: [docs](../../docs/triggers.md)); `monthly` (the owner's results page: [docs](../../docs/results.md)); the n8n schedule file | [README](outbound/README.md) |
| `reliability` | Brings outside data in without losing or doubling a record: the missed billing month, the email platform's campaigns and its "sent" webhooks, all through `core`'s client | [README](reliability/README.md) |
| `inbound` | Form and email intake, scoring, routing inside a latency budget, the rep's context packet | [README](inbound/README.md) |
| `revenue` | Deals gone quiet, lost deals worth another try and leads nobody followed up with, as one call list; `listed` keeps the first time each was listed. `invoices` reads the accounting system's files, and `slipping` finds who stopped or orders less, and `win_back` finds whom to contact there and writes the email | [missed revenue](../../docs/missed-revenue.md), [slipping customers](../../docs/slipping.md), [winning them back](../../docs/win-back.md) |
| `cli` | One command per file, all listed under [Commands](#commands) | [runbook](../../docs/runbook.md) |

### Commands

In `cli`, one line each, in alphabetical order. Add a new one in its place.

- `by_hand`: `make by-hand`
- `campaign_metrics`: a local program that serves counts per test version
- `connect`: `make integrations`
- `crm_cleanup`: `make crm-cleanup`
- `crm_import`: `make crm-import`
- `crm_load`: `make crm-load`
- `crm_sync`: `make crm-sync`
- `crm_watch`: `make crm-watch`
- `crm_writeback`: `make crm-writeback`
- `data_ops`: `make data`
- `demo`: `make demo` and its steps
- `inbound_run`: `make inbound-run`
- `lead_check`: `make lead-check`
- `missed_revenue`: `make missed-revenue`
- `outbound_run`: `make outbound-run`
- `outbound_send`: `make outbound-send`
- `page`: the buttons over the commands, in the browser: [page](../../docs/page.md)
- `regular_check`: `make regular-check`, and what `scripts/regular_check.sh` runs every hour
- `regular_state`: what the regular check keeps, and its clearing up
- `results`: `make results`
- `run_health`: a health record after each run
- `slipping`: `make slipping`
- `totals`: the results screen's counts since the start
- `triggers`: `make triggers`
- `win_back`: `make win-back`

`scripts/` holds developer tools (engine pin check, dependency audit, fixture makers, CI summary gate) and one thing customers
run, `regular_check.sh`, which turns the regular check on and off.

## Where each build moved

| Build | Now in |
| --- | --- |
| 1. Revenue data layer and data quality | `quality` (`dedupe`, `checks`), `data` |
| 2. Signal-based outbound | `outbound`; its fit and timing score is in `scoring`, its mock enrichment in `enrichment` |
| 3. Integrations and reliability | `reliability`; the client and webhooks are in `core` |
| 4. Account copilot with evals and drift | `copilot` (with `lessons`, `prompts/`, `results/`), `evals` |
| 5. Inbound qualification and routing | `inbound` |
| Bring-your-own integrations | `connections`, `enrichment`, `calendar_booking`, `email_sending`, `ai_model` |
| Real-CRM connectors and sync | `crm`, `cli/crm_import.py`, `cli/crm_sync.py` |
