# EGM critic structural review: Build 5 spec draft 1

Structural review of Build 5 (inbound routing): spec, README, code and tests

I ran the checks before reviewing. `tests/test_inbound.py` passes 48/48 with 100% line and branch coverage of `inbound.py`. A full demo run into the scratch folder reproduces every number in the README. The stage order in the spec matches `process()`. I found no Blockers.

**1. Major: the spec and README describe the "enrichment found nothing" rule wrongly**
- **Scope:** spec, Fallbacks table row 2 and stage 8; README "Fallbacks"; `inbound.py:193`.
- **Finding:** The docs say a `200 null` answer is scored "on intent alone". The code (`company.get("headcount") if company else employees`) also uses the warehouse headcount when the answer is `None`. So a known account that enrichment cannot find still gets its fit points. The only test for this case (`test_a_new_company_not_found_is_scored_on_intent_alone`) uses a new company, which has no warehouse headcount, so it cannot tell the two rules apart.
- **Recommendation:** Pick one rule. Either fix the docs ("intent plus warehouse headcount for a known account") or change the code. Add a test with a known account whose lookup returns null.

**2. Major: the routing-latency max in the README is not produced by any output**
- **Scope:** spec "Primary metric" (p50, p95 and max for both metrics); README table row 2; `report()` at lines 434–445.
- **Finding:** `report()` gives `route_p50` and `route_p95` but no `route_max`. The demo does not print one either. The README's "4.25 s" routing max is correct, but I only got it by working it out from `leads[]`, so it cannot be checked from the report.
- **Recommendation:** Add `route_max` to `report()` and to the demo's latency line. Otherwise, drop the max from the spec and the README for routing.

**3. Major: `process()` is too large to read or test in parts**
- **Scope:** `inbound.py:291–423`, about 133 lines in one function.
- **Finding:** One function holds:
  - building the lookup tables
  - the shape check and the intake check
  - eight stages with early `continue`s
  - the calendar retry `while True` loop
  - the write loop

  It is about 50% longer than the largest function in Build 2 (`outbound.build_leads`, about 90 lines). Only the full pipeline can be tested; there is no smaller unit.
- **Recommendation:** Pull out three private helpers, with no new types:
  - `_intake(submissions, dlq, monitor)`: returns the valid submissions.
  - `_book(calendar, rep, route, email_hash, received, fits)`: returns `(rep, slot, fallbacks)`.
  - `_write(client, op, path, body, writes, dlq)`.

  The loop body is then just the stage rules, and the calendar fallback order can be tested directly.

**4. Major: two routing rules have no real test, though coverage is 100%**
- **Scope:** spec Verification ("covers every stage and fallback with negative tests"); `inbound.py:309–313, 379`; `tests/test_inbound.py`.
- **Finding:** These rules have no test that checks the behaviour:
  - Stage 7: when several accounts share a domain, the oldest id wins and `merged_into` is followed.
  - Stage 8: a customer or an account with an open deal is "routed regardless" (the `won_or_open` rule, including `outcome == "won" or stage != "closed"`).

  Both are one-line expressions, so line and branch coverage cannot see whether they are right. Separately, `test_an_unowned_account_is_scored_and_sent_to_an_sdr` asserts `"routed" if points >= QUALIFY_AT else "nurture"`, where `points` comes from `inbound.score` itself. The code is checked against itself. `qualifying_new_domain()` uses the same circular check.
- **Recommendation:** Add tests for:
  - two accounts on one domain, one merged into the other → the oldest id or the merge target is used;
  - an unowned account with an open deal and a score under 50 → `routed`;
  - the same account with only lost deals → `nurture`.

  Replace the conditional assert with a fixed expected outcome.

**5. Major: the scoring rule is copied from Build 2, and a private Build 2 helper is used**
- **Scope:** `inbound.py:190–196, 224`.
- **Finding:**
  - `inbound.score` hard-codes Build 2's fit points (headcount 50–1,000 → 25) and timing points (series A/B → 15) instead of reusing them. A change to Build 2's weights will silently drift from Build 5. That goes against the Ponytail rule "reuse what exists".
  - `_enrich` calls `outbound._valid_company`, a private name in another build.
- **Recommendation:** In `outbound.py`, split out a public `fit_timing(company)` (and use it in `outbound.score`), and rename `_valid_company` to `valid_company`. Then `inbound.score` becomes the intent points plus `fit_timing(...)`, with the headcount fallback. The change is small and no new abstraction is needed.

**6. Major: neither document follows the template used by Builds 1–4**
- **Scope:** `docs/designs/05-inbound-routing.md` and `builds/05_inbound_routing/README.md`, heading structure.
- **Finding (spec):**
  - Non-goals is an inline paragraph inside Goals, not its own H2 section.
  - These sections are missing: Alternatives considered, Risks and mitigations, Implementation Plan (Files, Interface, Demo step, Tests), and EGM review summary.
  - Design uses bold run-in labels where specs 02–04 use numbered H3 subsections.
- **Finding (README):** These sections are missing: "Why this and not X", "What this proves, and what it doesn't" and "What I learned". It adds "Results" and "Known limits" instead.
- **Recommendation:** You asked to keep things concise, so keep the content short but restore the shared headings. At minimum:
  - In the spec: make Non-goals an H2, add a short "Alternatives considered", and rename Verification to "Implementation Plan > Tests".
  - In the README: fold Known limits into "What this proves, and what it doesn't".

  If the slimmer shape is deliberate, say so in the spec's Status line.

**7. Nit: `test_environment=True` is an unnamed limit**
- **Scope:** `inbound.py:349`; spec stage 3.
- **Finding:** With this flag, `email-validator` accepts special-use domains such as `.test`. It is demo-only, and neither a code comment nor Known limits says so.
- **Recommendation:** Add a comment such as `# shortcut: test_environment accepts .test domains; drop it for real intake`.

**8. Nit: two pieces of code can never run**
- **Scope:** `inbound.py:330` and `:196`.
- **Finding:**
  - `_when(...) or sample_data.AS_OF` can never reach the fallback, because the line above already rejected a submission where `_when` is falsy. It also parses the time twice.
  - `INTENT.get(kind, 0)`: the default only matters for `support`, and a support request leaves before scoring. Yet `test_score...` asserts `score("support", None, None) == 0`.
- **Recommendation:** Parse the time once and keep the result. Use `INTENT[kind]` and drop that assert.

**9. Nit: helpers copied from other modules**
- **Scope:** `inbound.py:77, 206`.
- **Finding:** `_json` is a verbatim copy of `reliability._json`. `_ts` is the same as `sample_data._ts`, plus `astimezone`.
- **Recommendation:** Reuse one copy (for example, a public `sample_data.ts`), or accept the copy and say why in a one-line comment.

**10. Nit: two classes share the name `MockCRM`**
- **Scope:** `inbound.py:157`.
- **Finding:** `inbound.MockCRM` is a Transport. `outbound.MockCRM` has a different interface (`enroll_sequence`). Two builds' tests and the demo import both modules, so the shared name is easy to mix up.
- **Recommendation:** Rename it `MockCRMTransport`, or give it a docstring that points at the difference.

**11. Nit: the write loop has a special case inside it**
- **Scope:** `inbound.py:405–418`.
- **Finding:** The loop goes over a tuple of two writes, then skips one with `if op == "hold_slot" and slot is None: continue`.
- **Recommendation:** Make two direct calls through the `_write` helper from finding 3, with `if slot:` on the second.

**12. Nit: the down-calendar pick in `sample()` is hard to follow**
- **Scope:** `inbound.py:531–539`.
- **Finding:** A four-line comprehension re-runs enrichment and scoring to choose which calendar is down. It splits `s["email"]` by `@` four times.
- **Recommendation:** Work out `domain` once in a small loop, so the oracle is readable.

**13. Nit: the spec and README differ in small details**
- **Finding:**
  - Spec Latency budget says "Before each call". Writes are never checked against the budget, which is correct but not what it says; it should read "before each read".
  - README says intent "other 15", but the code's name is `general`.
  - README Known limits leaves out two limits the spec lists: the duplicate rule is per address, and the 6 s budget is hand-picked.

**14. Nit: the build's tests depend on the demo script's private helpers**
- **Scope:** `tests/test_inbound.py:335–345`.
- **Finding:** The test imports `demo._tables` and `demo._picked`.
- **Recommendation:** Call `outbound.build_leads` directly, which is all `_picked` does in two lines.

**15. Nit: the demo's re-run ignores the no-budget setting**
- **Scope:** `scripts/demo.py:506`.
- **Finding:** In `_inbound`, the second `process` call leaves `budget` at its default, so a `defaults=True` run re-runs with a 6 s budget. It is harmless, because every submission is a redelivery on the re-run.
- **Recommendation:** Pass the same `budget` to both calls.

I did not review the full diff of `Makefile`, `pyproject.toml`, `tests/test_demo.py` or `tests/test_warehouse.py` beyond the parts listed above. I made no edits. The scratch demo output is in `/tmp/claude-0/egm5/scratch-structural/out/`.
