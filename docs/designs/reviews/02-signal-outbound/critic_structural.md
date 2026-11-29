# Structural report

Target: `docs/designs/02-signal-outbound.md` (draft 1), lines 1-220. Standard: feature-spec-standard.md. Mode: REVIEW.

Heading levels, tables and relative links are sound; required sections present in some form.

## Blocker
None.

## Major
- M1. Risks lack mitigations, a scale bullet and a failure-modes bullet (run-stopping conditions from §4 and §6).
- M2. The flow diagram omits contact selection, copy checks and the plan; it hides whether `no_contact` filtering happens before round robin (changes rep assignment and possibly the 193). Redraw left to right; reorder §6/§7 if needed.
- M3. `dq.freshness(signals, "seen_at", every_row=True)` omits required keyword-only `max_age` and `now`.
- M4. The plan's `counts` keys are never listed; suppression has no key name; unclear whether `stale` is a count.

## Nit
- N1. Alternatives is an H3 under Design (same as Build 1).
- N2. `Risks` could be `Risks and mitigations`.
- N3. Unnumbered H3 after §1-§10.
- N4. "All six" pieces are not mapped to sections.
- N5. Payload notation inconsistent (set-literal look).
- N6. Scoring summary contradicts itself ("needs fit or timing" vs "strength 1.0 qualifies alone").
- N7. Ponytail, n8n source and the brief are not linked.
- N8. Diagram code block has no language tag.
- N9. `applied` is vacuously true with zero leads.
