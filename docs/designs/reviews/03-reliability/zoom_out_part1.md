# Zoom Out report (Stage 5)

Target: docs/designs/03-reliability.md (draft 1), full file.

Verdict: solves the stated problem simply and reuses `with_retry`, `Backoff`, `idempotency_key`, `DeadLetterQueue`, `dq_checks` and `warehouse.load`. Gaps are in what it leaves undone for Build 2.

## Blocker
None.

## Major
- M1. Build 2's shortcuts naming Build 3 (`outbound.py` enrichment retry/DLQ, enroll idempotency key) stay open, yet Alternatives says the client is reused by Build 2. Move them onto `Client`, or reword the comments and drop "Builds 2".
- M2. The Build 2 gap is never shown closed: webhook touches go only to already-touched contacts. Add a check that an `email_sent` for a contact Build 2 picked moves it to `recently_touched`; update Build 2's README on what still blocks n8n.

## Nit
- N1. `plant` vs `plan`. N2. "webhook refusals" duplicates R1. N3. Say which rows the billing seam suite runs on.
- N4. Keep seams and R1-R4 out of `gtm_guard`. N5. "Lands 9" overcounts (malformed JSON cannot land).
- N6. List the demo.py `--only`/`needs_db`, Makefile and mypy path changes. N7. Say how Bandit/Semgrep are installed.
- N8. Section 1 repeats the Interface; shorten. N9. client.py/webhooks.py already exist as drafts.

No false compromise detected.

Verified: `with_retry` has no Retry-After; billing PK `(account_id, month)`; 402 rows over 9 pages, bad rows on pages 3 and 7, 249 good rows on first-try-failing pages; only `gtm_guard/client.py` imports `urllib.request`; Build 2 cooldown 30 days, existing touches 1-25 days old.
