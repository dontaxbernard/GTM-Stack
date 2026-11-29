# Structural Goldfish Review: Build 1 part 2, scorecard, audits and guarded merges (lines 1-205)

Mode: REVIEW. Target Standard: Feature Specification Standard.

## Extracted structure

- H1 (line 1): Build 1, part 2: data-quality scorecard, scheduled audits and guarded merges
  - Untitled preamble (lines 3-11): status, governance, what PR 1 and PR 2 shipped
  - H2 (line 13): Words used here, 5 bold-term bullets
  - H2 (line 25): Problem, prose plus a 4-item numbered list
  - H2 (line 41): Primary metric, one 4-column table (lines 47-50)
  - H2 (line 56): Goals, 7-item numbered list
  - H2 (line 72): Non-goals, 6-item bullet list
  - H2 (line 84): Design
    - H3 (line 86): 1. Completeness (`dq_checks.completeness`), python fence
    - H3 (line 98): 2. Duplicate rate (`dedupe.duplicate_rate`, `dedupe.after_safe_merges`), python fence
    - H3 (line 110): 3. The audit suite and the scorecard, prose only
    - H3 (line 120): 4. Scheduled audit (`.github/workflows/audit.yml`), yaml fence
    - H3 (line 154): 5. Guarded merges, python fence
    - H3 (line 179): 6. README, prose only
  - H2 (line 186): Alternatives considered, 2-column table, 5 rows
  - H2 (line 196): Risks and mitigations, 2-column table, 5 rows

Hierarchy: one H1, eight H2s, six H3s, all under Design. No skipped levels. All four code fences are opened and closed. Section order follows the standard (problem, goals, non-goals, design, alternatives, risks) and matches the sibling spec `02-signal-outbound.md`.

Blueprint mapping:

| Standard area | Target section | Status |
| --- | --- | --- |
| Problem Statement | Problem (line 25) | Present |
| Goals & Non-Goals | Goals (line 56), Non-goals (line 72) | Present, adjacent |
| Proposed Architecture | Design (line 84) | Present; no single data-flow view across sections 1-5 |
| Alternatives Considered | Alternatives considered (line 186) | Present; no row covers Design 5 |
| Risks & Mitigations | Risks and mitigations (line 196) | Present; no security or failure-mode row for Design 5 |

## Findings

### 1. Unescaped pipe breaks the Risks table row
- Severity: Major
- Affected scope: line 201
- The mitigation cell contains `` `|` `` inside a code span. In GitHub-flavored Markdown an unescaped `|` splits a table cell even inside backticks. The row renders with three cells in a two-column table, and the text after the pipe is lost or misplaced. This is the same failure the row describes. Write it as `` `\|` ``.

### 2. Alternatives table has no entry for the guarded-merge design
- Severity: Major
- Affected scope: lines 154-177 (Design 5) against lines 186-194
- Design 5 is the only part of the spec that sends writes outside the process. The five Alternatives rows cover the CRM's own duplicate rules, the scheduler, the artifact upload, the engine install and completeness per field. None covers the shape of the merge write. Options left unexamined: one batch call instead of one call per match, sending `needs_review` matches as well (rejected only in Non-goals, line 76, with no trade-off stated), or recording merges in the plan file with no mock CRM at all. The only rationale given is "mirroring Build 2's CRM sync" (line 156). The Alternatives Rule asks for documented rejections.

### 3. Risks table has no row for the write path or its security limits
- Severity: Major
- Affected scope: lines 154-177 against lines 196-204
- The standard requires security implications and failure modes. The Risks rows cover the workflow, Markdown escaping and the import move. None covers Design 5. Examples: a later caller passes an approver and real merges are written; `survivor_id` reaches the URL path (handled by `quote(..., safe='')` at line 171, but that mitigation is not listed as one); `merge_plan` changes signature from `merge_plan(result)` (current `dedupe.py` line 114) to `merge_plan(result, synced)` (line 173), which breaks the existing caller and tests. Add rows, or say in each row why the risk does not apply.

### 4. "README contract" and "the owner's plan" are cited but not linked or defined
- Severity: Major
- Affected scope: lines 7, 39, 69
- Goal 6 (line 69) passes only if the README "follows the README contract". No file in the repo defines that contract; a search for "README contract" finds only this spec. Line 7 quotes "the owner's plan" with no link either. Design 6 (lines 181-184) lists the README sections, which partly covers the gap. Either link the source or state that Design 6 is the contract.

### 5. Placeholder SHAs in the workflow code block
- Severity: Nit
- Affected scope: lines 135, 138
- `actions/checkout@<same SHA as ci.yml>` and `actions/setup-python@<same SHA as ci.yml>` are placeholders, not values. The SHAs already exist in `.github/workflows/ci.yml` (`3d3c42e5aac5ba805825da76410c181273ba90b1` for checkout v7.0.1, `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` for setup-python v7.1.0). Put them in so the block can be copied as is.

### 6. `if: always()` step has no fallback when the scorecard file is missing
- Severity: Nit
- Affected scope: lines 143-145
- If `make audit` fails before writing `out/scorecard.md` (for example, an import error), `cat` also fails, and the summary page shows nothing. The step is meant to run on failure, so that is the case it has to handle. Either state that the scorecard is always written before any check can fail (true of the current `step_audit`, `scripts/demo.py` lines 81-83), or guard the `cat`.

### 7. Example call omits a required keyword
- Severity: Nit
- Affected scope: lines 101 and 108
- The signature makes `max_rate` keyword-only with no default (line 101). The example on line 108 calls `duplicate_rate(after_safe_merges(...), name=...)` without `max_rate`. Line 113 gives the value (0.01). Add `max_rate=0.01` to line 108 so the two agree.

### 8. Signature blocks are typed unevenly
- Severity: Nit
- Affected scope: lines 91, 101-102
- Line 91 types every parameter. Lines 101-102 leave `accounts` untyped, while Goal 7 requires mypy strict. Use `Sequence[Mapping[str, Any]]`, which is what `find_duplicates` takes (`dedupe.py` line 71).

### 9. H3 headings name code identifiers inconsistently
- Severity: Nit
- Affected scope: lines 86, 98, 110, 120, 154, 179
- Sections 1, 2 and 4 put the identifier or path in parentheses. Sections 3, 5 and 6 do not, though each has one (`dq_checks.SuiteReport.to_markdown`, `dedupe.sync`, `builds/01_revenue_data/README.md`). Use one pattern for all six.

### 10. Blank header cell in the metric table
- Severity: Nit
- Affected scope: line 47
- The first header cell is empty (`| |`). It renders, but the column has no name for screen readers or for a reader skimming the table. Use "Metric".

### 11. Link style is inconsistent; external references are bare
- Severity: Nit
- Affected scope: lines 3, 10, 11, 21
- Line 11 links the sibling spec. Line 10 names `tests/test_warehouse.py` as a bare code span. Line 3 cites the Ponytail repository and commit with no link. Line 21 cites rule GG6 with no pointer to its definition (`packages/gtm_guard/__init__.py` line 12). Link the repo files and the external commit the same way.

### 12. Untitled preamble carries scope content
- Severity: Nit
- Affected scope: lines 3-11
- Lines 7-11 say what PR 1 and PR 2 shipped and what this spec covers. That is the scope boundary, but it sits above the first heading where it cannot be linked to. The sibling specs use the same layout, so this is a convention, not a defect. A short "Context" H2 would make it linkable.

### 13. "first" on line 112 is ambiguous
- Severity: Nit
- Affected scope: line 112
- "gains the three rows, first" could mean "first of all" or "placed first in the suite". Goal 1 (line 59) shows the intent is the second reading. Write "placed before the six existing checks".

## Summary

The heading hierarchy is clean, and every section the standard requires is present and in order. One table row will render broken (finding 1). Design 5, the write path, is the part of the spec with no Alternatives row and no Risks row (findings 2, 3). Goal 6 depends on an unlinked contract (finding 4). The rest are formatting and consistency nits.
