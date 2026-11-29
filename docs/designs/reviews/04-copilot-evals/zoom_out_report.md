# Build 4 design review: Zoom Out and Inventive Catalyst (Goldfish)

Target: docs/designs/04-copilot-evals.md (draft 1, full file)

Verified: ran `scripts/demo.py --only eval` (exit 0, output matches the doc's numbers: 94.4% / 55.6%, 12 of 12 agreement, 1 drift alert in 2026-W48); read `eval_harness/__init__.py`, `copilot.py`, `lessons.py`, `demo.py` step_eval/step_copilot, prompts, CHANGELOG, `results/copilot-v2.json`, the golden fixture, Makefile, pyproject mypy config; read brief Build 4 and §7.4/§8; simulated accepting a new `copilot-v3` from scratch-copied prompts; probed `lessons.buyer_side_cause` with seller-side text; read `drift_report.json` shifts.

**Part 1: Zoom Out (Skeptical Architect)**

## Blocker

1. **The max-drop gate compares the accepted version with itself (§7, lines 186-189).** `make eval` gates `ACCEPTED` against `results/<ACCEPTED>.json`, and the CHANGELOG says a prompt change is a new version with a freshly written result. So the baseline is always the same run, the drop is always 0, and only the 85% floor can fire. In the simulation, a new `copilot-v3` gated against its own result passed with no reasons, whatever its score versus v2. Fix: gate the accepted version against the previous accepted version's committed result. One way is a small committed `accepted.json` that holds the version and its pass rate. Make the doc say what "baseline" means.

## Major

2. **"Checks every other version is blocked" turns CI red when a successor is as good as the last version (line 188; `demo.py` lines 226 and 278).** In the simulation, once v3 was accepted, v2 was not blocked (94.4%, drop 0), so `step_eval` returns False and `make eval` exits 1. Fix: assert only that the named regression fixture `copilot-v1` is blocked, and do it in a test, not as a CI rule over all versions.
3. **The objection pass rate partly measures a word list the author wrote to match the test phrasings (§3, §5).** `copilot.REASONS` expands each loss code into the same words the golden phrasings use ("too expensive", "budget", "next quarter", "too busy", "no champion"). The six golden phrasings are also the six `traffic.OBJECTIONS`, and the doc's "12 phrasings" is 6 phrasings asked on 2 accounts each. Fix: mark `REASONS` as a `shortcut:`, add objection phrasings written without looking at `REASONS`, and report their pass rate on its own line.
4. **The company-supplied AI cannot pass the grounding checks with the inputs it gets (§10).** Golden inputs hold only `task`, `account_id` and `objection`, with no sources. `grounded_check` and `expected_citations_check` need corpus ids such as `opp-00051`, which that AI never sees, so its score will measure the missing sources rather than its answers. Fix: have the harness export, for each case, the request it would send (prompt text plus the retrieved sources with their ids) and a hash of that file. Score the returned answers against that same file.
5. **The lesson eval has no way to take in a real `/gtm` write-up (§9).** Only the 12 made-up golden write-ups and the 1 committed fixture lesson are checked, so "I eval my own AI" never runs on a new session's output. Fix: add an input path (`EVAL_ARGS="--lessons-dir <dir>"`, the same pattern as §10) that fails on any write-up that breaks a rule. State in the doc that real write-ups come in through it.
6. **`buyer_side_cause` passes seller-side text, and 12 of 12 agreement cannot show this (§9).** "We changed the subject line on Tuesday as planned and sent it to them." passed, because `them` counts as the buyer and `as` counts as a cause word. The same person wrote both the labels and the checks, so their agreement does not test the checks independently. Fix: drop pronouns and `as`/`if`/`once` from the word lists, or require the buyer word in the clause that holds the cause. Add seller-side negatives to the golden set, and call the agreement number "self-labelled" in the doc.
7. **The engine pin is stated but not checked against the plan (line 18, §9 shortcut).** The doc pins `70bbce4` and defers checking the lesson rules "to the next pin bump". The owner's plan is to bump to the commit after PRs 24 and 25 merge, before Build 4 starts. Fix: say whether `70bbce4` is that commit. If it is not, bump first and confirm the lesson rules against the engine in the same change.

## Nit

8. `copilot.grounded_check` overlaps `eval_harness.citations_check`, and the harness version cannot be reused because it fails refusals. Give `citations_check` a known-ids argument and an allowance for an empty list on a refusal, so Build 5 can reuse it.
9. Some detail is too low-level for a design doc: rounding to 6 places, BM25 tie order, the stop-word list, the exact output keys. Move these to code comments or the build README, and keep the interfaces and data flow here.
10. `out/drift_report.json` uses the same name as the brief's §8 `scripts/drift_report.py`, which reports governance drift. Rename the output to `out/copilot_drift.json`.
11. The primary metric "drift alerts per week" has no target. State one: 0 on clean weeks and at least 1 on the planted week.

**Part 2: Inventive Catalyst (Mode: REVIEW)**

## Major

12. **Two of the four drift metrics cannot move (§6, §8).** The doc accepts this as the cost of a deterministic CI. In the run, `schema_valid_rate` and `judge_score` shifted 0.0 in every week: MockModel always returns valid output, and MockJudge gives one score to every answer. So only refusal rate and length are actually monitored, which falls short of brief §7.4 ("not theater"). Resolution (Blessing in Disguise, fault injection): in tests, add one simulated week per metric with a planted fault, such as malformed outputs or per-case `MockJudge.scores` below the pass score. Every alert path is then proven, and the default stays fixed-score. Secondary liabilities: more simulated scenarios to maintain, and a risk of tuning thresholds to the planted faults.
13. **The fix for item 4 has costs of its own.** The offline export avoids a live call, but the AI's answers no longer come from the copilot's own retrieval (Extraction: the harness writes the request file, and the seat answers it outside the harness). Secondary liabilities: a manual hand-off step, and exports that go stale when the corpus changes, which the request-file hash must catch.

## Nit

14. The two hard misses are accepted as the price of not using embeddings (Alternatives). The loss reason is a closed set of three, so a reviewed lexicon that maps the objection to a reason and then filters deals by that reason would close most of the gap with the standard library alone (Segmentation). Secondary liabilities: the lexicon needs upkeep, and it could overfit the golden set unless held-out phrasings (item 3) stay in.
15. A drift alert is written to a file, and nothing acts on it. Brief §7.4 calls an alert a first-class output. State who reads it, and that real mode exits non-zero on an alert (Self-Service). Secondary liability: false alarms can block a run until someone triages them.
