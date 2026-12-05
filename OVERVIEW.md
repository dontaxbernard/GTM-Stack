# GTM Stack: overview

GTM Stack runs a company's go-to-market data: it reads the CRM, scores its data quality, finds duplicate
accounts, turns buying signals into routed leads, keeps integrations reliable, checks AI output, and routes
inbound leads with a brief for the rep. It sits around the GTM Engine, which decides which outreach tests to
run and whether they won. Setup and day-to-day operation are in the [README](README.md) and the
[runbook](docs/runbook.md).

## Architecture

```
CRM (HubSpot, Salesforce)  --read-only connector-->  warehouse (9 tables)  -->  data-quality scorecard
                                                          |
             signals, enrichment, billing, email  -->  modules     -->  merge plans, leads, routing, briefs
                                                          |
                                                GTM Engine (sealed plans, lessons; read-only)
```

Every outside call goes through one guarded client: reads on an allow-list, writes only after a person's yes,
anything unknown denied, with retries, idempotency keys and a dead-letter queue. The CRM connector declares
reads only, so it cannot change the CRM.

## GTM Engine

[gtm-platform](https://github.com/dontaxbernard/gtm-platform) decides what to
test in outbound email and whether it won, then turns results into lessons that carry across companies.
This repo installs it at one pinned commit, `8fc6f40`.

- Sealed, pre-registered tests: a plan edited after it was sealed is refused. Minimums of 300/500/1,000
  emails delivered per variant for low/medium/high confidence (80/90/95% chance to beat the control).
- Lessons are promoted at 2+ companies for a segment lesson, 3+ for a universal one.
- A fail-closed guard with 14 rules: anything not explicitly allowed is refused.
- 1,242+ tests (1,242 at engine PR 25; PRs 26-32 add more); 100% line + branch coverage on the engine package;
  ~230 stress-test scenarios across two trials.
- A live read-only run against a real sending tool: no files saved, no key exposed.
- No AI model calls: promotion and the weekly loop are deterministic.

## Builds

Each build is verified on generated sample data (2,000 fictional accounts) with planted problems and an
answer key, so every result below is checked exactly on each pull request. The stack only reads the engine's
sealed plans and lessons, through the engine's own schema and seal checks.

| Build | Business metric | Verified result (sample data) |
| --- | --- | --- |
| [1. Revenue data layer and data quality](src/gtm_stack/quality/README.md) | CRM completeness and duplicate rate | 97.1% complete; duplicates 3.8% now, 1.3% projected once the 54 safe merges are approved. 80 of 80 planted duplicates found, 0 in clean data |
| [2. Signal-based outbound](src/gtm_stack/outbound/README.md) | Qualified leads routed to a rep with a ready sequence | 223 leads from fresh buying signals |
| [3. Integrations and reliability](src/gtm_stack/reliability/README.md) | Records lost, doubled or forged where outside data enters | 200 / 6 / 3 with single-try calls and no checks; 0 / 0 / 0 with this build |
| [4. Account copilot with evals and drift](src/gtm_stack/copilot/README.md) | Eval pass rate, and drift alerts per week | 94.4% (34 of 36) on the accepted prompt, with a stand-in model; weaker prompts blocked in CI; 1 drift alert, in the planted week only |
| [5. Inbound qualification and routing](src/gtm_stack/inbound/README.md) | Time to first context (the rep's call brief), and routing latency | Under planted outages, the slowest lead has its brief in 4.25 s and a rep and slot in 4.4 s (6 s budget); 43.65 s with batch retry settings and no budget |

Shared across modules: the guard, `core` (reads on an allow-list, writes only after a person's yes, anything unknown
denied), one guarded client with retries, duplicate-safe writes and a dead-letter queue that keeps failed
records for replay, a data-quality suite, and an eval harness with a CI regression gate. Nothing writes to a
live system: every merge, CRM sync and CRM assignment is refused until a person approves it.

| Connector | Reads | Writes |
| --- | --- | --- |
| HubSpot (CRM v3 objects and search, v4 associations; service key) | companies, contacts, deals, their company links | none |
| Salesforce (REST query API; client-credentials sign-in) | Account, Contact, Opportunity | none |

## Quality gates

| Gate | Where it runs |
| --- | --- |
| ruff, mypy strict, Bandit, pip-audit | Every pull request (`make lint`) |
| pytest with 100% line + branch coverage, including every refusal path | Every pull request, Python 3.11 to 3.13 |
| Each build's demo step against its planted answer key, then the full demo cold | Every pull request, one named step per build |
| Eval regression gate: golden set, accepted prompt, lesson rules, drift | Every pull request; a pull request that moves the baseline is flagged |
| Data-quality audit on a fresh seed, scorecard on the run page | Daily |
| Secret scan of the full history, CodeQL, CodeRabbit review | Every pull request |
| Release of the tested commit with a SHA-256 checksum | Every merge to main, once `ci` passes |
| Dependabot updates (Python packages, Actions), OpenSSF Scorecard | Weekly |

## Verify it

Open the [ci runs on `main`](https://github.com/dontaxbernard/gtm-stack/actions/workflows/ci.yml?query=branch%3Amain):
each gate above is a named step. Locally: `make setup ENGINE_SRC=../gtm-platform`, then `make test` and
`make demo` (exits 1 if any step gives a wrong answer).

## Known limits

- The CRM is real (read-only), and enrichment can be the business's own Apollo or People Data Labs account
  (ZoomInfo experimental; Clay waits on the hosted app's receive address; see
  [docs/integrations.md](docs/integrations.md)). Inbound routing can hold time on the reps' own Google or
  Outlook calendar ([docs/calendar.md](docs/calendar.md)), and the copilot can use the business's own AI model
  once it passes the golden set ([docs/llm.md](docs/llm.md)). Outbound email can go through the business's own
  Gmail, Outlook, SendGrid or Mailgun, preview-only by default ([docs/email.md](docs/email.md)). Billing is
  still a mock, and the demo uses mock enrichment and sends no email.
- Builds 2 to 5 run on the sample warehouse; pointing them at the synced CRM warehouse is next. The scheduled
  sync itself (incremental, daily full run with deletes, Salesforce sign-in renewal, field mapping) has shipped.
- Build 4's demo model is a deterministic stand-in: its pass rate measures retrieval and prompt settings, not how a
  real model writes. A business's own model is measured by `evaluate` on the same golden set.
- Build 5's latencies are simulated from fixed mock timings.
