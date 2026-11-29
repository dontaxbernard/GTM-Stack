# Structural Goldfish Review: Build 1 duplicate account detection (lines 1-71)

Mode: REVIEW. Target Standard: Feature Specification Standard.

## Extracted structure

- H1 (line 1): Build 1: duplicate account detection
  - Untitled preamble (lines 3-4): status and governance line
  - H2 (line 6): Problem, with one 3-column table (lines 12-16)
  - H2 (line 21): Done means, with a numbered list of 4 items
  - H2 (line 30): Design, with six bold run-in labels (Match key, Skipped rows, Survivor, Kind, Guardrail, Bad input), no H3s
  - H2 (line 59): Not in this build (named, not built), with a 3-item bullet list
  - H2 (line 66): Risks, with a 2-item bullet list

Heading hierarchy is clean: one H1, five H2s, no skipped levels, no stray H3+. The table is well formed (header, separator and three rows each with three cells), and its counts (27 + 27 + 26 = 80) match the generator in `packages/sample_data/__init__.py` (`j % 3` over 80 plants). No code fences are opened, so none are left unclosed.

Blueprint mapping (standard section, then the target section that matches it):

| Standard area | Target section | Status |
| --- | --- | --- |
| Problem Statement | Problem (line 6) | Present, renamed |
| Goals & Non-Goals | Done means (line 21) plus Not in this build (line 59) | Present, split across two non-adjacent sections |
| Proposed Architecture | Design (line 30) | Present, renamed; data flow and output shape not laid out |
| Alternatives Considered | none | Missing |
| Risks & Mitigations | Risks (line 66) | Present, mitigations incomplete; scalability and security limits not covered |

## Findings

### 1. Missing mandatory "Alternatives Considered" section
- Severity: Blocker
- Affected Scope: Whole document (no section between Design, line 30, and Risks, line 66)
- Discrepancy and rationale: The standard's Alternatives Rule makes an evaluation of alternatives mandatory and says a spec that proposes a single path fails. The target proposes one design (domain-only match key, last-two-labels reduction, source-count survivor) with no section listing rejected options. The closest material is scattered: line 37 ("no fuzzy name scoring is needed") and line 63 (fuzzy matching listed as out of scope). Neither is an alternatives section, and neither gives a concrete trade-off rationale. At a minimum the reader needs rationale for rejecting fuzzy name scoring, the Public Suffix List now (deferred only by the shortcut note on lines 38-39), and other survivor rules (for example oldest record or most activity). The spec needs a dedicated H2 such as `## Alternatives considered`, one entry per option, each with a concrete technical or scope reason.

### 2. Risks section lacks the required limit categories and paired mitigations
- Severity: Major
- Affected Scope: Risks, lines 66-70
- Discrepancy and rationale: The standard's Risks & Limits section requires failure modes, security implications, scalability limits, and a mitigation for each. In the target:
  - The risk on line 70 (planted data proves the mechanism, not real-world recall) has no mitigation.
  - The risk on lines 68-69 puts its mitigation in the same sentence instead of pairing risk and mitigation consistently.
  - No scalability limit is named, for example grouping cost as the account count grows, or memory for a stdlib-only in-memory pass.
  - Security implications are not named in this section. The merge-approval control appears only in Done means #3 (lines 26-27) and Guardrail (lines 51-53).
  - Known failure modes are stated elsewhere but not repeated here: the multi-part suffix mis-grouping in the shortcut note (lines 38-39), and the blank or undotted domain handling under Bad input (lines 55-57). A reader who checks only Risks will miss them.
  - Fix: retitle the section to `## Risks and mitigations`, give every bullet a "Mitigation:" clause or use a two-column table, and add the suffix-list, scalability and security entries.

### 3. Proposed Architecture does not lay out the data flow or the output contract
- Severity: Major
- Affected Scope: Design, lines 30-57
- Discrepancy and rationale: The standard asks the architecture section to cover component layout, data flows and ecosystem integration. Design lists matching rules, but these points are left implicit:
  - **Input:** which warehouse table and columns the module reads (`domain`, `source_ids`, `merged_into` and `account_id` are mentioned piecemeal).
  - **Output:** the structure of the merge plan. Its fields are not enumerated. These outputs are named in different places: the `dup>original:kind` string (line 23), the `needs_review`/`safe` flag (lines 51-52), and the bad-input count (line 56).
  - **Demo integration:** how the "one demo step" (line 32) hooks into `scripts/demo.py`, and how the precision/recall exit code (line 24) fits beside the existing `found_vs_planted` check.
  - Fix: add a short "Inputs and outputs" (or "Data flow") sub-block under Design that names the input, the plan record fields and the demo hook.

### 4. Goals and Non-Goals are split and not labelled as such
- Severity: Nit
- Affected Scope: Done means (line 21), Not in this build (line 59)
- Discrepancy and rationale: The standard pairs Goals and Non-Goals. Here they are two separate H2s with Design between them, so the scope boundary has to be put together from two places. Either keep them adjacent (move "Not in this build" to directly follow "Done means"), or label them `## Goals (done means)` and `## Non-goals`. Also, "Done means" works as acceptance criteria; it never states the goal itself, which a fresh reader has to infer from line 18.

### 5. Section titles differ from the standard's vocabulary
- Severity: Nit
- Affected Scope: Lines 6, 21, 30, 59, 66
- Discrepancy and rationale: Problem, Done means, Design, Not in this build (named, not built) and Risks map to the standard's areas, but none uses its name. The standard calls its list "non-exhaustive examples", so this is not a hard violation. Still, aligned names (Problem statement, Goals, Non-goals, Proposed architecture, Alternatives considered, Risks and mitigations) make the blueprint check mechanical. The parenthetical in line 59's heading is unusual heading content and belongs in body text.

### 6. Shortcut note merges into the preceding paragraph and wraps an inline code span across lines
- Severity: Nit
- Affected Scope: Design, Match key, lines 34-39
- Discrepancy and rationale: Lines 38-39 have no blank line before them, so they render as part of the Match key paragraph. They also open a single backtick code span on line 38 and close it on line 39. CommonMark accepts this, but it renders as one long monospace run inside prose, and many linters and editors flag a code span that crosses a line break. Fix: put a blank line before it and render it as a blockquote or an italic note, or keep the code span on one line.

### 7. Design subsections use bold run-in labels rather than headings
- Severity: Nit
- Affected Scope: Design, lines 34-57
- Discrepancy and rationale: Six distinct rule blocks are bold-prefixed paragraphs, so they do not appear in a heading outline or table of contents, and they cannot be linked as anchors. H3 headings (`### Match key`, and so on) would keep the hierarchy valid (H2 to H3) and make each rule addressable for reviewers.

### 8. Inconsistent notation for the answer-key entry format
- Severity: Nit
- Affected Scope: Line 9 and line 23
- Discrepancy and rationale: Line 9 writes the format as `dup_id>original_id:kind`. Line 23 writes it as `dup>original:kind`. One canonical form should be used in both places.

### 9. External and internal references are not linked
- Severity: Nit
- Affected Scope: Line 3, line 27, line 32, line 64
- Discrepancy and rationale: The document contains no links. "DietrichGebert/ponytail at `ebd8654`" (line 3) names a repo and commit without a URL. `gtm_guard` (line 27), the demo (`scripts/demo.py`, implied by line 18 and line 32) and the sample-data generator (implied by line 8) are named without paths. A fresh reader cannot follow them. Fix: add a link or a repo-relative path for each.

### 10. Untitled preamble carries status metadata
- Severity: Nit
- Affected Scope: Lines 3-4
- Discrepancy and rationale: The status and governance line is a free-text paragraph between the H1 and the first H2. That is acceptable, but a consistent metadata block (for example "Status:", "Governed by:", "Build:" on separate lines, or a small table) would separate document metadata from content and is easier to parse mechanically.

## Verdict

The structure is clean: valid hierarchy, a well-formed table and consistent list markers. The spec does not yet meet the Feature Specification Standard because the mandatory Alternatives Considered section is missing (Blocker 1). Two more gaps should be fixed before approval: the Risks section is incomplete (Major 2) and the architecture section has no data-flow or output contract (Major 3).
