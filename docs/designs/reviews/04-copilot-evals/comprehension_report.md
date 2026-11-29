# Comprehension report: 04-copilot-evals.md

## What this proposes

Build 4 adds a read-only account copilot for AEs. It answers research, call-prep and objection requests from warehouse rows and engine lessons, cites every source by id, and refuses when it has nothing to cite. A deterministic stand-in model (MockModel) stands where a real AI would go, so pass rates measure retrieval and prompt settings, not writing. An eval harness runs a 36-case golden set through five checks plus a fixed-score judge and gates CI on the accepted prompt version (v2 passes 94.4%, putting v1 back fails the gate). Weekly drift detection runs on simulated traffic and alerts on a planted refusal spike. The same harness checks lesson write-ups against three engine rules and is ready to score exported answers from a future company-supplied AI.

## How the existing system works, per this document

The repo already has shared packages: `eval_harness` (checks, `MockJudge`, `gate`, `drift`, `EvalReport`), `gtm_guard` (wraps reads and writes under a declared policy), `dq_checks` (data-quality suites) and `warehouse` with `engine_link.read_engine`. A seeded sample-data generator fills a five-table SQLite warehouse and plants bad rows (stale signals, orphan contacts, a duplicate account). The GTM Engine is a separate private repo, pinned at `70bbce4`, whose `/gtm` sessions write lesson files. Build 4 replaces a stub eval and its `golden-v1.json` fixture from an earlier skeleton.

## Blocker

None.

## Major

1. **Gate baselines (sections 7, Primary metric).** The doc says the accepted version is gated "against its committed result" and every other version "is blocked", but not what baseline the other versions are compared to, or where "accepted" is recorded (a file, a setting, the changelog). State the baseline each version is gated against and the single place that names the accepted version.
2. **`make eval` exit rule (Demo step, line 284).** "Exits 1 if any expected answer is wrong" is ambiguous when two golden cases are known to fail on purpose. Say whether the expected outcome is "the recorded pass rates and known misses match" and that the two hard objections do not fail the run.
3. **Undefined guard terms (section 1).** "Declared read", the policy format, the `warehouse://` and `engine://` bindings and "rule GG7" assume the reader knows `gtm_guard`. Add one sentence defining a declared read and what GG7 requires, or link the `gtm_guard` docs.
4. **What a lesson refusal does to requests (section 1).** "One bad lesson file refuses them all" does not say whether the copilot then refuses every request, refuses only lesson-using ones, or answers without lessons. State the outcome and whether the corpus suite sees it.
5. **Company-AI export contract (section 10).** The exported `output` must pass `schema_check` and `grounded_check`, which means it must use the exact five fields and this corpus's source ids, but the doc does not say so or say what "the case input" looks like. Spell out the required output shape and that the AI must receive and cite these same source ids.
6. **Lesson evidence terms (section 9).** "`dec-` decision id" and "delivered-per-arm count" are engine concepts never defined here. Add one line on what an evidence row, a decision and an arm are.

## Nit

1. **Planted data (sections 2, 5, 8).** "Planted" stale signals, orphan contacts and "planted duplicate with no history of its own" assume the reader knows `sample_data`. Add a line to "Words used here" saying the generator deliberately plants these bad rows and what a duplicate account is.
2. **"Real mode" (lines 28, 142).** Used as if the copilot has a mode switch, but no switch is described. Say "a future real-model path, not built".
3. **"Seat" (lines 9, 32).** Say it means a paid licence or account for the company AI.
4. **Ponytail and EGM (lines 14-15).** Given as repo@sha with no link and "full mode" unexplained. Add links and one phrase on what full mode means.
5. **Stub eval (line 267, 274).** "The skeleton's stub eval" is the only mention of the skeleton. Name the build or file it came from.
6. **Lesson count (line 60, 160).** "The engine's own committed lesson" (singular) versus "each engine lesson" and "the fintech engine lesson". State how many committed lessons exist at `70bbce4`.
7. **`{{persona}}` (line 209).** Say why a template placeholder counts as naming a buyer (lessons are written with persona placeholders).
8. **Output types (line 145, 172).** "The right types" are not listed. Give the type per field.
9. **Tests list (lines 290-293).** No test is named for drift alerts, the 20-point/20% threshold, or "every other version is blocked". Add them or say they are covered elsewhere.
10. **`pyproject.toml` change (line 276).** No reason is given. Say what changes in it.
