# Comprehension Goldfish report: Build 1, duplicate account detection

Mode: REVIEW. Scope: feature_range.md (all) and detailed_range.md (all). No document standard applied.

## What this proposes

A new standard-library module, `builds/01_revenue_data/dedupe.py`, finds duplicate accounts in the sample CRM data by reducing each account's domain to its last two labels (lowercased and trimmed, trailing dot removed) and grouping accounts that share that key. Rows that already have `merged_into` set are excluded. Rows with a blank, missing or dotless domain are excluded too, and they are counted. In each group, the record with the most source systems in `source_ids` survives, with ties going to the lowest `account_id`. Every other member is labelled `spelling` (same host), `domain_alias` (differs only by a leading `www.`) or `subsidiary` (anything else). Subsidiary matches are flagged `needs_review` and the other two `safe`. A `score` function compares the matches exactly against the planted answer key and returns a `CheckResult`. A new `dedupe` step in `scripts/demo.py` prints found versus planted counts by kind, confirms that clean data yields zero matches, writes `out/merge_plan.json`, and exits 1 on any mismatch. Nothing is merged or written to the warehouse.

## How the existing system works, per this document

A sample-data generator produces 2,000 accounts and plants 80 duplicates in three regular patterns (27 spelling, 27 domain_alias, 26 subsidiary). It records them in `answer_key["duplicate_accounts"]` as `dup_id>original_id:kind` strings. The generator can be run with `plants=False` to produce clean data. Original accounts carry CRM, product and billing ids, while planted duplicates carry only a CRM id. A demo script has an audit step that loads warehouse rows and currently only prints the planted count. A guard layer, `gtm_guard`, classifies `crm.merge_accounts` as a write that needs a person's approval (`ASK`). There is an existing data-quality module (`dq_checks`) whose `CheckResult` objects appear on a shared scorecard. The project's quality bar is `make test` with 100% line and branch coverage, ruff, and mypy strict.

## Findings

### 1. Major: the output artifact, the merge plan, is never specified
- **Affected scope:** feature_range "Done means" item 3, "Guardrail"; detailed_range "Demo and wiring" (`out/merge_plan.json`).
- **Rationale:** The merge plan is the build's only deliverable ("The plan is the output"), and a person is meant to approve it. But the document never says what it contains. It does not say whether it is a JSON list of `Match` objects, whether it includes `needs_review`/`safe`, whether it includes the skipped-row count, or whether it is grouped by survivor. A reader cannot tell what the approver sees, and cannot tell what a later "approved write path" would consume.

### 2. Major: the input row shape is assumed, not stated
- **Affected scope:** `find_duplicates(accounts: Sequence[Mapping[str, Any]])`; "Match key", "Skipped rows", "Survivor".
- **Rationale:** The algorithm depends on the fields `domain`, `merged_into`, `source_ids` and `account_id`, but no account schema is given. The document does not say what type `source_ids` is (a list, or a dict keyed by system?), how "number of source systems" is counted from it, or whether `account_id` is a string compared lexically or a number. The type of `account_id` matters for the "lowest `account_id`" tie-break and the "same answer on every run" guarantee. A "name" field is mentioned in the Kind table but plays no role in the algorithm. That is fine, but it adds to the impression that the schema lives elsewhere.

### 3. Major: project-specific systems are referenced without definition or link
- **Affected scope:** `gtm_guard`, `ASK`, `crm.merge_accounts`, "the warehouse", "the audit step", `dq_checks.CheckResult` (aliased as `dq.CheckResult` in the signature), "the same scorecard as the other checks", "the sample data" and its `plants` parameter.
- **Rationale:** Each of these is part of this project, and the document neither explains nor links any of them. A new reader can infer roughly what they are, which is how the paraphrase above was written, but that paraphrase is a guess. Examples: where the answer key comes from (which function or module returns `answer_key`), what other values `gtm_guard` can return besides `ASK`, and what the scorecard is. The `dq` vs `dq_checks` naming is also unexplained (presumably an import alias).

### 4. Major: the demo's run order and its prerequisites are assumed
- **Affected scope:** detailed_range "Demo and wiring", first bullet.
- **Rationale:** The step runs "on the warehouse rows already loaded by the audit step". The document does not say whether `--only dedupe` therefore still runs the audit step or loads the rows itself, or whether it fails when run alone. It is also unclear how the clean-data check obtains clean data: does it regenerate with `plants=False`, or load a second warehouse? The sentence "The audit step's 'for the dedupe step to find later' line goes" means nothing without seeing the current demo output.

### 5. Nit: the word "skipped" is used for two different things
- **Affected scope:** feature_range "Skipped rows" (already-merged rows) vs `find_duplicates` docstring ("the count of rows skipped for an unusable domain") and "Bad input".
- **Rationale:** The "Skipped rows" heading describes `merged_into` rows, but the returned count includes only bad-domain rows. A reader may expect the already-merged rows to be in that count. Renaming one of them (for example "Already-merged rows" vs "unusable-domain count") would remove the ambiguity.

### 6. Nit: "Ponytail" and its `shortcut:` annotation convention are not explained
- **Affected scope:** feature_range line 3, lines 38-39.
- **Rationale:** The document gives a repository and commit for Ponytail and a one-line gloss ("the smallest change that fully solves the problem"). It does not say what "full mode" means, or that the backtick-quoted `shortcut: ...` line is a Ponytail convention for recording a known simplification. A reader may take that line for a stray code fragment.

### 7. Nit: the "Build 1" framing and the directory name are not tied together
- **Affected scope:** the title, and `builds/01_revenue_data`.
- **Rationale:** The document does not say what a "build" is in this project, or why a dedupe module lives under "revenue_data". It reads as part of a series the reader has not seen. This is low impact, but a single sentence would make the document stand alone.

### 8. Nit: the type of the `score` signature's `matches` parameter is missing, and so is the mapping to answer-key strings
- **Affected scope:** detailed_range, the `score` signature.
- **Rationale:** `matches` has no annotation, while the rest of the interface is fully typed under mypy strict. Presumably it is `Sequence[Match]`. The document also does not state that `score` renders each `Match` as `duplicate_id>survivor_id:kind`, dropping `action`. That rendering is implied by "Done means" item 1, but it is never written down. It also assumes that the survivor always equals the planted original, which the `source_ids` rule is what guarantees.
