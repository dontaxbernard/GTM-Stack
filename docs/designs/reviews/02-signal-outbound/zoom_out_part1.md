# Zoom Out report (stage 5, part 1)

Target: `docs/designs/02-signal-outbound.md` (draft 1). Mode: REVIEW, zoom-out standard and Ponytail.

Verdict: no Blockers. Context sufficient; root problem addressed; shared packages reused; 760 suppressed and 1,140 enriched verified against `sample_data`; 12 distinct owners; one signal per account.

## Major
1. The freshness rule is written twice and the copies disagree: `dq_checks._parse` treats a bare date as UTC midnight (fresh), the spec calls it stale. The "must equal" cross-check would fail on a bare date. Write the rule once.
2. The CRM sync builds the approved-write and idempotency path that Build 1 deferred and Build 3 owns (`MockCRM` idempotency, `duplicate` counter, computed `applied`). Keep refusal and audit plus one approving test; make `applied` a constant `false`; name idempotency as a shortcut for Build 3. "As Build 1 does" is inaccurate: Build 1 never sends anything through `gtm_guard`.
3. The n8n workflow schedules the demo harness (planted-answer proofs), not the pipeline. State that limit as a shortcut in the spec and README.

## Nit
4. Two shapes for one sequence (`Step` dataclass vs dict); keep the dict.
5. Strongest-signal, unknown-account and merged rules never fire on the sample; keep them, and report 0.
6. Accounts with strength < 1/3 cannot qualify but are still enriched; note it in Risks.
7. `seniority` is used for ranking; "active" undefined; the audit sink and audit count are not specified; `applied` vacuous with no leads; the n8n check claim needs paths.
