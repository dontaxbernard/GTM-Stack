# Structural report

Target: docs/designs/03-reliability.md (draft 1), lines 1-292.

Headings nest correctly and follow 02's house order; fences closed and tagged; both relative links resolve.

## Blocker
None.

## Major
1. Risks covers security only. Add failure modes, scale (DLQ one JSON file, 10 MB cap, in-memory Monitor, contiguous pages) and data exposure.
2. Alternatives cite "not approved" / "the brief" without a link. Link the brief or give a technical trade-off.
3. Alternatives miss: DLQ storage (file vs table), webhook auth (HMAC+timestamp vs other), loading (`ON CONFLICT DO NOTHING` vs upsert).
4. `ingest` used in section 6 before it is defined. Define it there.
5. Line 110 reads as if `with_retry` already honours `Retry-After`; mark it as a change.
6. Section 9 is a gated run step, not architecture. Give it its own H2.

## Nit
7. Split Lost / Doubled bullets. 8. Suite calls drop positional args; write in full or mark as shorthand.
9. Diagram names should match section names. 10. Use H4s inside section 8. 11. Shorten the section 9 heading.
12. Add an EGM review summary and revised status after review.
