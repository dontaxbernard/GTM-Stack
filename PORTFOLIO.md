# GTM Engine and the stack around it

A go-to-market (GTM) system for outbound sales: an engine that decides which outreach tests to run and
whether they won, and five builds around it covering data quality, lead generation, integrations, AI
evaluation and inbound routing. Short on time? Start with [Review this in 10 minutes](#review-this-in-10-minutes).

## The flagship: GTM Engine

[gtm-platform](https://github.com/dontaxbernard/gtm-platform) (private; access on request) decides what to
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

## The stack around it

This repo holds the systems the engine depends on: who to test on, where the data lives, how integrations
stay reliable, how AI output is checked, and how inbound closes the loop. It only reads the engine's sealed
plans and lessons, through the engine's own schema and seal checks. Every build runs on generated sample data
(2,000 fictional accounts) with planted problems and an answer key, so each result can be checked exactly. No
keys are needed.

| Build | Business metric | Result on the sample |
| --- | --- | --- |
| [1. Revenue data layer and data quality](builds/01_revenue_data/README.md) | CRM completeness and duplicate rate | 97.1% complete; duplicates 3.8% now, 1.3% projected once the 54 safe merges are approved. 80 of 80 planted duplicates found, 0 in clean data |
| [2. Signal-based outbound](builds/02_signal_outbound/README.md) | Qualified leads routed to a rep with a ready sequence | 223 leads from fresh buying signals |
| [3. Integrations and reliability](builds/03_reliability/README.md) | Records lost, doubled or forged where outside data enters | 200 / 6 / 3 with single-try calls and no checks; 0 / 0 / 0 with this build |
| [4. Account copilot with evals and drift](builds/04_copilot_evals/README.md) | Eval pass rate, and drift alerts per week | 94.4% (34 of 36) on the accepted prompt, with a stand-in model; weaker prompts blocked in CI; 1 drift alert, in the planted week only |
| [5. Inbound qualification and routing](builds/05_inbound_routing/README.md) | Time to first context (the rep's call brief), and routing latency | Under planted outages, the slowest lead has its brief in 4.25 s and a rep and slot in 4.4 s (6 s budget); 43.65 s with batch retry settings and no budget |

Shared across builds: `gtm_guard` (reads on an allow-list, writes only after a person's yes, anything unknown
denied), one guarded client with retries, duplicate-safe writes and a dead-letter queue that keeps failed
records for replay, a data-quality suite, and an eval harness with a CI regression gate. Nothing writes to a
live system: every merge, CRM sync and CRM assignment is refused until a person approves it.

## Quality gates

| Gate | Where it runs |
| --- | --- |
| ruff, mypy strict, Bandit, pip-audit | Every pull request (`make lint`) |
| pytest with 100% line + branch coverage, including every refusal path | Every pull request, Python 3.11 to 3.13 |
| Each build's demo step against its planted answer key, then the full demo cold | Every pull request, one named step per build |
| Eval regression gate: golden set, accepted prompt, lesson rules, drift | Every pull request; a pull request that moves the baseline is flagged |
| Data-quality audit on a fresh seed, scorecard on the run page | Daily |

## Review this in 10 minutes

1. **See it pass (2 min).** Open the [ci runs on `main`](https://github.com/dontaxbernard/gtm-stack/actions/workflows/ci.yml?query=branch%3Amain):
   each gate above is a named step. With engine access, run it locally instead:
   `make setup ENGINE_SRC=../gtm-platform`, then `make demo` (exits 1 if any step gives a wrong answer).
2. **Read the numbers (3 min).** Each build's README, linked in the table above, opens with its metric and
   how the demo measures it.
3. **Check the safety model (2 min).** Read `packages/gtm_guard/__init__.py`: deny beats ask beats allow, and
   unknown or broken input is a deny. Build 5's README, under Results, shows 131 CRM assignments refused
   without a person's yes and nothing written.
4. **Check the engine boundary (1 min).** `packages/warehouse/engine_link.py` reads the engine's files with
   the engine's own checks; a tampered plan stops the whole load
   (`test_tampered_plan_is_refused_and_nothing_partial_loads` in `tests/test_warehouse.py`).
5. **Watch a gate block a regression (2 min, needs the local setup).** In
   `builds/04_copilot_evals/copilot.py`, set `ACCEPTED = "copilot-v2"` and run `make eval`: the gate fails
   (pass rate down 5.6 points, baseline mismatch). Revert the line.

## Known limits

- Every outside system is a mock (CRM, enrichment, billing, email platform, calendar), so the results show
  the logic works on planted cases, not performance on real data.
- Build 4's model is a deterministic stand-in: its pass rate measures retrieval and prompt settings, not how a
  real model writes.
- Build 5's latencies are simulated from fixed mock timings.
