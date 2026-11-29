# Comprehension report

Mode: REVIEW. Target: `docs/designs/02-signal-outbound.md` (draft 1). FeatureRange lines 1-220, DetailedRange lines 221-348. Read the target only.

## What this proposes

A daily batch job in one Python module (`outbound.py`) that turns per-account intent signals into rep leads: drop signals older than 90 days; skip unknown or merged accounts; skip customers and open deals; look up headcount and funding stage through a fake enrichment vendor; score out of 100 (intent 60, fit 25, timing 15), qualify at 60; give each qualified account its CRM owner or a round-robin rep; pick the most senior contact and fill a three-step template sequence; run four deterministic copy checks; try to enroll the lead in a fake CRM. Every outside call goes through `gtm_guard`; CRM writes need a person's approval, so the demo refuses and audits every write and writes a plan with `applied: false`. An exported n8n workflow (never run) schedules the step at 06:00.

## How the existing system works, per this document

A seeded sample-data generator builds a 2,000-account warehouse and plants problems recorded in an `answer_key`. Shared packages: `gtm_guard` (policy of reads/writes, audit, approval, idempotency keys), `eval_harness` (checks on generated output), `dq` (freshness, null rate). Build 1 marks duplicates with `merged_into` and writes a plan never applied. `scripts/demo.py` runs named steps. "The engine" is referenced but not defined.

## Findings

1. Major: `gtm_guard` and rule ids GG5/GG6 are never defined (audit record contents, approver shape, unknown-action behaviour).
2. Major: "the engine", "test arm" and "sealed plan" are never defined.
3. Major: "qualified" is ambiguous: before or after the contact check; routing happens before the contact check, so a no-contact account may take a round-robin slot.
4. Major: "active accounts" in routing is undefined.
5. Major: `eval_harness` objects (`ev.Case` third argument, `MockJudge`) are assumed; how `check_copy` relates to `COPY_CHECKS` is not stated.
6. Nit: stage counts do not visibly add up; zero `unknown_account`/`merged` in the demo data is not stated.
7. Nit: the Hypothesis property may be false: a name like "Http Labs" would fail `copy_safe`; the alphabet must be precise and the `http` match's case stated.
8. Nit: `dq_checks.freshness` vs `dq.freshness` naming.
9. Nit: the null-rate input (all rows sent to enrichment, misses included) should be stated.
10. Nit: "Ponytail full mode" is not explained.
11. Nit: `$GTM_STACK_DIR`, `say`, the `audit` step and `AS_OF` are undefined; "the brief" is unnamed.
12. Nit: fields used from accounts, contacts and opportunities are only implied.
13. Nit: a future `seen_at` is not covered; `applied` is vacuously true with zero leads.
