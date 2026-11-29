# Codebase Details report

Target: `docs/designs/02-signal-outbound.md` (draft 1), lines 221-348.

Verified correct: `guarded` calling convention, GG6 refusal and audit, raising approver refused, `False` passes through, query string dropped; `idempotency_key`, `GuardRefused`; `ev.Case` positional, `ev.Check`, `ev.deterministic`; `dq.null_rate`, `dq.freshness` (with `every_row`, `observed` is the stale count); `warehouse.rows`; `needs_db` in `demo.main`; answer key fields; `hypothesis` pinned; the three path-config locations. Prototype: 100 stale equal to the answer key, 760 suppressed, 1,140 to enrichment; clean data 0 stale, 0 missing-owner leads.

## Blocker
- B1. The n8n command cannot import the demo's modules without `PYTHONPATH` (verified `ModuleNotFoundError`). Use a make target or set the path; test the exact command.

## Major
- M1. Enrichment mapping unspecified; numbers depend on it (other mappings: 37/224/4, 41/320/7).
- M2. 200-account numbers missing; round robin is 0 at 200 accounts.
- M3. Freshness differs from `dq_checks._parse` on bare dates; reuse its rule and name the fixtures.
- M4. Hypothesis property false as written; give the exact strategy, case-insensitive `http`, subject budget.
- M5. "Active accounts" undefined; does `""` count as no owner?
- M6. Vendor names vs the neutrality gate: check digests; keep code names neutral.
- M7. `check_copy` cannot build its case: `Lead` has no `role`; steps-to-output conversion unstated.

## Nit
- N1. Full `dq.freshness` call. N2. Steps as plain dicts in the body. N3. Null-rate rows; zero-row failure. N4. Name the audit sink; check its count. N5. `applied` empty case. N6. Null seniority rank. N7. Approver must return `True` exactly. N8. Step order and docstring entry in `demo.py`. N9. `MockCRM` constructor.
