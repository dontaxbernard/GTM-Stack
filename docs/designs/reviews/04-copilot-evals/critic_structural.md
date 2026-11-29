# Structural report

Target: docs/designs/04-copilot-evals.md (draft 1), lines 1-259, against the feature-spec standard.

## Blocker
None.

## Major
1. Alternatives: "Native or no-code eval tools" (line 244) names no tool and rejects them with "none is approved", which is not a technical trade-off. Name one or two tools and state the concrete cost (a hosted service, data leaving the repo, a new dependency) next to the approval point.
2. Alternatives cite "the brief" (lines 232, 244) as the reason for rejection without a link or a quoted rule. Link the brief, or quote the line it rests on, and keep the technical reason (new dependency, needs a model to make the embeddings) as the main reason.
3. Alternatives miss three choices the design depends on: exported JSON-lines file vs a live adapter for the company-supplied AI (section 10); committed per-version result files vs one baseline file (section 7); keeping a fixed-score MockJudge vs no judge until one is approved (section 6). Add one bullet for each with the reason it lost.
4. Risks covers failure modes and security but no scale limits, which the standard requires. Add a bullet on corpus size and BM25 run time in pure Python, a golden set drawn from 200 accounts only, and drift tested on 400 simulated requests.
5. Risks leaves out two failure modes the design creates: one bad lesson file stops every lesson being read (line 109), and the company-AI export file is outside input (malformed lines, wrong case ids). Add both, with the mitigation for each.
6. The changes to the shared `eval_harness` package are spread over sections 6, 7 and 8 (three new checks, `Baseline.from_json`, `gate` and `drift` now taking a `Summary`, drift in points). Gather them in one subsection that lists each change and says what else already calls `gate` and `drift`.
7. The design diagram (lines 91-101) has no path for section 10, the company-supplied AI, even though dual target is named in the opening and in Goal 6. Add a line: exported answers --> same 5 checks --> gate vs the accepted result.
8. "Words used here" leaves out terms used in the design: `gtm_guard`, `dq_checks`, rule GG7, BM25, CI, ISO week, SHA-256, JSON lines, `EvalReport`, `Summary`, `Baseline`. Build 3's spec defines `gtm_guard` and `dq_checks` here, with links; add those and a one-line plain definition for the others.

## Nit
9. In the diagram, the "refuse" arrow joins the vertical line that leads to MockModel, so it looks as if a refusal goes through the model. Draw the refusal as its own exit to the output.
10. The diagram's names differ from the section names ("dq suite" vs "The corpus and its checks", "run_eval" vs "Checks and the judge"). Use the section names so the reader can find each box.
11. H3 headings are not built the same way: sections 1-5, 8 and 9 name code in brackets, sections 6, 7 and 10 do not. Section 8 writes `copilot.traffic` and then `log_traffic` and `weekly_drift` with no module, so the reader cannot tell where those two live.
12. Line 191 is a one-sentence paragraph about the `Summary` type at the end of section 7. Move it into the shared-package subsection from finding 6.
13. Goal 6 and section 9 both state the three lesson rules in full. Keep them in section 9 and have Goal 6 point to it.
14. The "Primary metric" heading is singular but the section lists four measures. Rename it "Primary metrics", or make one measure primary and list the rest under it.
15. "Relative shift for every metric" (line 243) gives its reason only as "see section 8". Add the half-sentence reason inline (a small rate moving 10% to 15% reads as a 50% change).
16. Links are uneven: `copilot.py` and the golden script are linked, but `lessons.py`, `prompts/` and the golden fixture files are not. Link each file the first time it is named.
17. Problem gives the copilot problem a consequence (a wrong answer reaches a buyer) but the lesson problem (lines 47-48) has none. Add one sentence on what goes wrong when a lesson breaks the rules.
