# Intermediate Zoom Out report (stage 8, on draft 2)

Verdict: no Blockers, 3 Majors, 7 Nits. Every printed number re-derived from the exact enrichment code (2,000 planted: 100 stale, 760 suppressed, 361 too weak, 27 of 779 not found, 222 leads, 4 round robin; 200: 20 leads, 0 round robin; 2,000 clean: 240 leads). Counts add up to 2,000.

## Major
1. The contact cooldown fails open on an unreadable or timezone-less `touches.at` (a trust boundary). Count it as recently touched; add a test.
2. The pre-enrichment filter's "361 too weak" has no count, its bound of 20 is coupled to the weights, and the "under 1/3" test boundary is wrong (0.325-0.333 is enriched). Give it a count and derive the bound, or drop the filter (it does not change the 222).
3. Scope gaps against the brief: signal ingestion (the warehouse table stands in for the feed) and TAM mapping. Add Non-goals lines.

## Nit
1. The per-row vs all-rows freshness cross-check proves nothing; keep the answer-key comparison.
2. Rounding mode unstated (`round` is half-to-even).
3. "Never email a contact in another sequence" covers only the engine's sequences.
4. The `owned` check is one-sided; check both directions and name the test's edit.
5. Exact code sits in Design.
6. A risk points at the wrong section for the data-exposure guarantee.
7. `outbound` must join `.PHONY`.

## Draft-1 Blockers
All four resolved: engine touches (contact cooldown); enrichment mapping (exact code); n8n command (`make outbound`); scoring summary.
