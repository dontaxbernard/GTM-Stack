# Implementation Readiness re-check (stage 9, on draft 2)

Verdict: close to ready; no Blockers, 4 Majors, 9 Nits. Re-derived every draft-2 number; the Hypothesis property holds (names at most 31 characters, subjects at most 54, bodies at most 253); guard and shared-package behaviour confirmed. All draft-1 readiness Blockers resolved.

## Major
1. The pre-enrichment bound is stated two ways (intent under 20 vs strength under 1/3), giving different numbers.
2. "361 too weak" has no count; "found nothing" is ambiguous between `not_enriched` and the null-rate numerator.
3. The phase checkpoint is wrong: locally the engine-dependent tests fail at collection, so `make test` needs the engine; locally only ruff, mypy and `tests/test_outbound.py` can run.
4. The vendor-name gate: this build adds "Clay" and "n8n" to tracked files; confirm the gate allows them.

## Nit
N1 write out the 200-account lines and the `:.1%` format; N2 the `owned` failure test must add an id; N3 pin the full counts dict; N4 the clean run's enrich, audit and `now`; N5 `enroll` returning `False`; N6 30-day boundary, `None` vs `""`, empty role, unknown kind; N7 define control characters; no non-mapping branch needed under `warn_unreachable`; N8 map checks to printed lines and failure wording; N9 `.PHONY`, URL-encode the account id, names over 40 characters, the docstring line.

## Resolution (author)
All four Majors are closed in the final spec: M1 and M2 went away when the pre-enrichment filter was dropped;
M3 is fixed in the Phases note (`make test` needs the engine); M4 is answered in Phases (the gate covers one
email vendor; n8n and Clay are tools the brief names). Nits are fixed or recorded in the spec's review summary.
