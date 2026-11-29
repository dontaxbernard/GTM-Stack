# Inventive Catalyst report (stage 5, part 2)

Target: `docs/designs/02-signal-outbound.md` (draft 1). Mode: REVIEW.

Verdict: no false compromise detected in the foundational architecture (n8n/Python split, rule scoring, templates plus deterministic checks, guarded CRM writes with no approver, retry/DLQ deferred).

## Finding 1 (Major): the idempotency key covers mutable content
`idempotency_key` hashes the whole body `{account_id, contact_id, owner_id, steps}`. A template edit, or a round-robin rep that changes from day to day as the unowned set changes, makes a new key, so a daily run re-enrolls the same contact. The planned test only re-sends an identical body. Resolution: key on business identity only (`account_id`, `contact_id`, `signal_id`) and store the full body under it; optionally route unowned accounts by a hash of `account_id` so the rep is stable without state.

## Finding 2 (Major): suppression ignores `touches`
All 1,140 fresh, unsuppressed accounts have a contact touched in the last 25 days by the engine's running campaign; for 567 (49.7%) the chosen contact is itself one of them. Resolution: exclude contacts touched within a cooldown window (a named shortcut) before choosing the contact, and count the skips.

## Nits
- A. `gtm_guard` already ships `with_retry` and `DeadLetterQueue`; the shortcut should say Build 3 wires them in.
- B. Signals on merged accounts could follow `merged_into` to the survivor (never fires on the sample: `merged_into` is always empty).
- C. Contact ranking uses `seniority`, not `role`.
