# Codebase Details report (Stage 9)

Target: docs/designs/03-reliability.md (draft 1), lines 293-end.

Verified: 400 customers each with a `2026-10-01` billing row; plants drop `2026-11-01`; 402 rows, 9 pages; rows 120 and 330 on pages 3 and 7 (249 correct); campaign id correct; touches 1-25 days old (inside the 30-day cooldown); `freshness:month` flips to pass; `touches`/`billing` columns, `dq_checks`, `guarded`, `idempotency_key`, `DeadLetterQueue` signatures match; no other module imports a network library. Note: `gtm_guard/client.py` and `webhooks.py` appeared on disk during the review (phase 1 started early).

## Blocker
1. The re-run puts the 9 bad items into the uuid-keyed DLQ again (18). Use a separate DLQ/Monitor, and say the failure scripts are used up.

## Major
2. demo.py: add `reliability` to `--only` choices and `needs_db`; add a "step alone builds the warehouse first" test.
3. `plant` vs `plan`.
4. `with_retry` change: duck-typed `getattr(exc, "retry_after", None)` (no import cycle); give the wait formula and test name.
5. `load(..., skip_existing=True)`: count inserted rows via `total_changes`; default path unchanged.
6. Name all path edits: pytest `pythonpath`, mypy `mypy_path`, Makefile `PYTHONPATH`, `.PHONY`, `reliability` target.

## Nit
7. `CallFailed` arguments differ between section 1 and Interface. 8. Write dq calls in full and name the schema constant.
9. Spell out the migration test edit. 10. "Later steps do not depend on it" refers to nothing; say `--only outbound` still gives the same answers.
11. Page 6 replay wording. 12. Define or link the README contract.
