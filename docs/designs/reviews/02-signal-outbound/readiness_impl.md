# Implementation Readiness report

Target: `docs/designs/02-signal-outbound.md` (draft 1), lines 221-348. Verdict: not ready (2 Blockers, 7 Majors).

Verified: hash-independent counts (2,000 / 100 / 760 / 1,140); guard behaviour (GG5 allow, GG6 refuse and audit, raising approver refused, query string dropped); `hypothesis` already pinned.

## Blockers
- B1. The enrichment hash-to-field mapping is unspecified but pins the printed numbers (two other mappings give 41/214/5 and 37/349/7). Give it as exact code.
- B2. The n8n command fails: `scripts/demo.py` needs `PYTHONPATH` (verified `ModuleNotFoundError: dedupe`). Use a Makefile target or set `PYTHONPATH`; assert the exact command in the test.

## Majors
- M1. At 200 accounts no missing-owner account reaches routing; list expected 200-account lines; round-robin failure coverage must come from a monkeypatched test.
- M2. Eleven failure conditions need a stated structure and listed tests.
- M3. Pipeline order and count attribution after scoring are undecided (`no_contact` vs round robin; `qualified == len(leads)`?).
- M4. The Hypothesis property is false as written (names like `http`, `a@b`, `x{y`); fix the alphabet, state case handling and template length budget.
- M5. Template text, `role` for `check_copy`, the steps-to-output conversion and malformed-output behaviour are left open.
- M6. No phasing or checkpoints.
- M7. The n8n file's full contents are not given.

## Nits
- N1. `dq.freshness` call missing `max_age`/`now`. N2. Bare-date mismatch with `dq_checks._parse`. N3. Null-rate rows and zero-row case. N4. Body `steps` format. N5. `applied = bool(leads) and refused == 0`. N6. Define "active"; round-robin start index. N7. Mock constructors. N8. One shared audit sink; check its count. N9. How the test proves `outbound` is an `--only` choice. N10. Unknown seniority ranks last.
