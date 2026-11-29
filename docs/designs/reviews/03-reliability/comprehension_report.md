# Comprehension report

Target: docs/designs/03-reliability.md (draft 1).

## What this proposes (FeatureRange, lines 1-292)
Build 3 adds one typed HTTP `Client` in `gtm_guard` that every outside call must use. It checks each call against the guard using the request it will actually send, retries transient failures with deterministic backoff, adds an idempotency key to writes, and records every call in a `Monitor` with alert rules R1-R4. Two pipelines use it against mocks: a paged billing pull that fetches the missing November month, checks each row at the seam, loads good rows once and dead-letters/replays failures; and a webhook receiver that checks HMAC signature and timestamp, shape, campaign and contact, dedupes on `event_id`, and turns `email_sent` events into touches. A planted plan with an answer key shows 0 lost, 0 doubled, 9 in the DLQ. One live read-only campaigns call waits for the owner's go.

## How the existing system works, per this document
`gtm_guard` does fail-closed policy checks with auditing and has unused retry, backoff, idempotency and DLQ helpers. Build 1's warehouse has a failing billing freshness check. Build 2 never saves sends as touches. `dq_checks` runs named suites. The demo is a chain of steps in `scripts/demo.py`.

## Implementation paraphrase (DetailedRange, lines 293-end)
Five phases: guard client and webhooks; reliability module; demo step and README; Bandit/Semgrep; live proof. The demo pulls, replays, reads campaigns, ingests webhooks, then re-runs to show nothing new is inserted, passing only on exact counts and a clean run with no alert.

## Blocker
None.

## Major
1. Lines 54-57 vs 222-251: the bad row at position 120 is on page 3, which fails first try, so the "before" pipeline loses it rather than lands it (8 land, not 9). Move the row or restate.
2. Lines 376-383: on the re-run the bad rows and refused webhooks would be dead-lettered again, breaking "DLQ holds exactly 9"; also unstated whether the failure script replays. Say how the re-run is isolated.
3. Line 232 vs section 7: "replay fails once more, then lands" reads as two replays. Say it is one replay call whose retry succeeds.
4. Lines 238-239, 385-387: each `email_sent` creates a new `wh-` touch for contacts that already have touches; explain why that is not a doubled record.
5. Undefined terms: Ponytail, EGM, GG5/GG6, `Action`, the `guarded` shortcut, `AS_OF`, `acc-gone-billing`, the brief, the engine, the bridge, README contract, demo steps.
6. Section 9: name the credential and say what the bridge is.

## Nit
1. `plant` vs `plan`. 2. Define "retries" in R3. 3. State the email hash algorithm and input. 4. Say only `X-Timestamp` is checked for staleness. 5. Link the `touches`/`billing` schema. 6. Link `dq_checks` and `DeadLetterQueue.replay`.
