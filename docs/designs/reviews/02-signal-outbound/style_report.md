# Style report

Target: `docs/designs/02-signal-outbound.md` (draft 1), lines 1-348. House style: `01-duplicate-detection.md`.

## Blocker
- B1. The scoring summary (lines 120-121) contradicts itself and the table. Real thresholds: fit+timing needs strength >= 0.34; fit only 0.58; timing only 0.74; neither 0.99. State these.

## Major
- M1. Goal 3 ("every qualified account gets an owner") vs the `unassigned` case: say the demo fails then.
- M2. The 193 headline is from a prototype but reads as measured: say "expected".
- M3. "Miss path is always exercised" overclaims for small inputs.
- M4. The 10% limit's reason is jargon.
- M5. The n8n verification names no commit or version.
- M6. "Referential checks are the guard here" names no check and does not say where it runs.
- M7. GG5, GG6, engine, test arms, sealed plan, "the brief", "lift" are undefined.
- M8. Many long sentences; split them.
- M9. The failure-condition list is one 70-word sentence; use bullets.

## Nit
- N1-N12: duplicate wording ("made-up number", "lands once/twice"); claim about model reuse stated as fact; value words ("fair", "theatre", "keep the door open", "acceptable"); unsourced Clay description and "firmographic"; diagram omits contact; "qualified", "cold sequence", "active" undefined at first use; mixed `true`/`True`; "proof" overclaims; "as Build 1 does" ambiguous; data-exposure list repeated three times; "owner" vs "rep".
