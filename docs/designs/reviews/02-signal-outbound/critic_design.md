# Design Critic report

Target: `docs/designs/02-signal-outbound.md` (draft 1), lines 1-220. Standard: feature-spec-standard. Verified: 100 stale, 60 missing owners, no signals on planted duplicates, audit drops query strings, funnel 2,000 -> 1,900 fresh -> 1,140 after suppression; 25 of the 1,140 are missing-owner accounts.

## Blocker
- B1. Suppression ignores prior outreach: every base account has a touch from the engine's campaign in the last 25 days, and nothing stops the daily run re-enrolling the same accounts for 90 days. Add a `recently_touched` rule and say what stops re-enrollment; re-derive the metric.

## Major
- M1. The 193 cannot be reproduced: the hash-to-headcount/stage mapping is not written down (three plausible mappings give 201, 159, 346). Write the mapping into the spec.
- M2. `approve(action)` gets only the Action, and every lead's Action is identical, so a person approves blind. Put the account id in the target path, or approve the plan as a batch.
- M3. No validation at the trust boundary: `strength` out of range or non-numeric, unknown `kind`, bad enrichment responses. Validate and count (`invalid_signal`, `bad_enrichment`).
- M4. CRM text goes into subjects unchecked for newlines/control characters (header injection once sent).
- M5. The idempotency key covers mutable copy and owner; key on business identity.
- M6. The n8n workflow runs the demo, not a production entry point; name the shortcut or add a CLI.
- M7. The freshness rule contradicts `dq_checks._parse` on bare dates; the `dq.freshness` call omits `max_age`/`now`.

## Nit
- N1. Real strength thresholds: 0.325 / 0.575 / 0.742.
- N2. `merged` never fires on the sample; duplicates awaiting approval would get outreach on real data.
- N3. The null-rate check must run on every lookup, misses included.
- N4. "Active accounts" undefined.
- N5. `applied` vacuous on an empty plan.
- N6. Contact ranking uses `seniority`.
- N7. URL-encode the domain in the enrichment target.
- N8. Cite an n8n version or commit.
- N9. Alternatives lack a native CRM workflow row (required by the README contract).
- N10. Risks omit re-enrollment, blind approval, idempotency drift.
