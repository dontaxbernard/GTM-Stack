# Inventive Catalyst Goldfish: REVIEW

Target: /home/claude/gtm-stack/docs/designs/01-duplicate-detection.md
Mode: REVIEW (initial strategic review)
Lens: false compromises and hidden contradictions (TRIZ)

## Step 0: does a real contradiction exist?

Mostly no. The core of the design is balanced. Using domain alone as the match key does not trade accuracy for
simplicity on this data: all three planted kinds share a registrable domain, so exact matching gives 1.0
precision and recall with no fuzzy scoring. The design also avoids several false compromises a weaker draft
would accept:
- The "safe vs. correct" tension on merges is handled by producing a plan, not by writing. The existing
  `gtm_guard` ASK rule stays the gate.
- Bad input is counted and reported, not dropped silently. Failure becomes a visible signal.
- Survivor choice is deterministic (most source systems, then lowest id), so nothing can flap between runs.
- The last-two-labels shortcut is named with a `shortcut:` comment and an upgrade trigger, as Ponytail
  requires. On a multi-part suffix it fails safe: unrelated `*.co.uk` hosts differ, so they fall into
  `subsidiary` and get `needs_review`. This is a bounded, declared limit, not a false compromise, so I do not
  raise it.

I found one real contradiction (Major, advisory) and one coupling point (Nit).

## Finding 1

1. **Severity**: Major (advisory)
2. **Affected scope**: Design, "Guardrail" and "Kind"; Risks, first bullet.
3. **False compromise**: The doc ties the `safe` / `needs_review` action to the domain signal alone, and
   assumes the person who approves the plan will catch shared-domain collisions. The Risks section says "the
   review flag and the person's yes are the safeguard" for two different companies on one domain. But the
   review flag does not cover that case. Two different companies on the same host (for example a shared
   hosting domain) are classed as `spelling`, and two that differ only by `www.` are classed as
   `domain_alias`. Both are marked `safe`. So the only real safeguard left is a person, and the plan tells
   that person the merge is safe. The doc treats "one identity signal, no fuzzy matching" as forcing
   "`safe` can only mean the domains agree". It does not. The record already carries a second, independent
   signal (`name`), and checking it costs one comparison, not a fuzzy scorer.
4. **Proposed resolution**: Segmentation / Extraction. Split the *match* decision from the *trust*
   decision.
   - Match stays domain-only, as designed.
   - The action becomes `safe` only when the domain kind is `spelling` or `domain_alias` AND the names are
     equal after the same light normalization the planted data needs: casefold, then collapse whitespace
     (`" ".join(name.split()).casefold()`). Anything else is `needs_review`.
   - This is exact equality, not fuzzy scoring, so the "no fuzzy name scoring" decision still holds.
   - It changes nothing on the planted data. A planted `spelling` duplicate (double space, upper case)
     normalizes back to the original name. A `domain_alias` duplicate keeps the same name. A `subsidiary`
     duplicate is already `needs_review`. The answer key, the precision/recall of 1.0, the `Match` interface
     and the clean-data result all stay the same.
   - After this change the Risks bullet is true as written: a shared-domain collision between companies with
     different names lands in `needs_review` instead of `safe`.
   - Test to add next to the planned ones: same host, different names → `needs_review`.
5. **Secondary liabilities**:
   - One more branch and one more negative test, which the 100% branch coverage rule requires.
   - On real data, true duplicates whose names differ by a legal suffix ("Inc", "Ltd") or punctuation will go
     to `needs_review`. That is more review work, but the error goes in the safe direction: a missed "safe"
     label costs a human a glance, while a wrong "safe" label risks a merge that destroys data.
   - Name normalization is a second rule that could drift from how sample data is generated. Keep it to
     casefold plus whitespace collapse, and grow it only when real data shows the need.

## Finding 2

1. **Severity**: Nit
2. **Affected scope**: Implementation Plan, "Demo and wiring".
3. **False compromise**: The plan says the dedupe step runs "on the warehouse rows already loaded by the
   audit step" and also offers `--only dedupe`. Those two promises pull against each other.
   - In `scripts/demo.py`, the loaded rows and the answer key exist only inside `step_audit` (`planted` and
     `tables` are local to that function).
   - The answer key is not in the warehouse.
   - So `--only dedupe` has neither the rows nor the key unless the audit step also runs. The plan accepts
     "reuse the audit step's state" without saying how the step stands alone.
4. **Proposed resolution**: Cheap Dispensables. The sample data is deterministic ("same seed, same
   numbers"), so regenerating it costs little and no state needs to be shared. Either:
   - extend the existing rule in `main()` that auto-inserts `audit` for `engine` so it also covers `dedupe`
     (the smallest change, and it already follows the house pattern), or
   - have the dedupe step regenerate `sample_data` itself and read its rows from `warehouse.db`, the way
     `step_engine` reopens the database.

   Name the chosen option in the plan, and add a test for `--only dedupe` on an empty `--out`.
5. **Secondary liabilities**:
   - Option 1: `--only dedupe` also prints the audit output and rewrites `warehouse.db`.
   - Option 2: the full demo generates the data twice (cheap at 2,000 rows), and there are two places that
     must use the same seed and size.

## Not raised (checked, balanced)

- Score as an exact set comparison: correct for a planted answer key. It is a deliberate invariant, not a
  compromise.
- The Hypothesis property test: Hypothesis is already installed in `.venv` and already used in
  `tests/test_gtm_guard.py`, so no new dependency is added.
- Leaving out applying merges, PSL and fuzzy matching: all three are named as out of scope, which matches
  Ponytail's "named, not built" rule.
