# Implementation Readiness report (Stage 9)

Target: docs/designs/03-reliability.md (draft 1), lines 293-end. Verdict: not ready.

## Blocker
1. The re-run puts the 9 bad items into the same uuid-keyed DLQ again (18, not 9). Use a scratch DLQ/Monitor for the re-run, or dedupe `put` by content hash; say whether re-run calls count toward R3.
2. `plant` vs `plan`: one function, two names.
3. DLQ reasons and item shapes are undefined, yet the demo checks "the planted reasons". List every reason string and item shape.

## Major
4. No signature for the `with_retry` Retry-After change. 5. `Client.__init__` missing from Interface; mutable `headers={}`.
6. `CallFailed` reason never specified; "HTTP <status>" undefined for status 0. 7. `MockBilling`/`MockEmail` unspecified; campaigns 503 missing from `Plan`.
8. Seam suite calls are shorthand; say which rows, check order, and `CheckResult` values. 9. demo.py wiring (`--only`, `needs_db`, clean warehouse, clean DLQ path) incomplete.
10. Bandit/Semgrep: no version, install method, command or pass bar; SonarQube (asked by the owner) not mentioned.
11. Checkpoints omit the 100% coverage gate; say how the https-only branch is covered.

## Nit
12. Name each path edit. 13. Pin planted choices (which redeliveries, how bad signatures are made, which rows bad rows copy, 0-based positions, "real account").
14. Idempotency key for `body is None`; non-numeric Retry-After; type of `contacts_by_hash`. 15. Monitor attempt counting and report JSON shape.
