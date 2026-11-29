# Intermediate Zoom Out (stage 8): 01-duplicate-detection.md (revised)

Reviewer: Skeptical Architect (Zoom Out Goldfish), Mode: REVIEW. Standard: zoom-out-standard.md. Governing
rule: Ponytail full mode (smallest complete change, named shortcuts).

## Verdict

**Pass, with one Major to fix before implementation.** The revision answered the stage 5-7 findings without
growing the design. It is still one standard-library module, one demo step, one test file and three config
edits. It has no new dependencies, no new shared abstraction, no config options, no caching or queues and no
write path. Each addition answers a named earlier finding, and each is either a trust-boundary check
(Ponytail: "never cut validation at trust boundaries") or a contract the earlier readers could not infer.
The added parts do not contradict each other. I found one new risk: the test plan specifies a test that
would fail, which breaks Goal 4. The other findings are Nits.

## 0. Context sufficiency

Pass. The Problem section names the planted data, the answer-key format, the three kinds and their counts
(all checked against `packages/sample_data/__init__.py`: `n_accounts * 4 // 100` = 80, split `j % 3` gives
27/27/26). It also states that the original keeps three `source_ids` keys and the duplicate keeps one
(`crm` only). The objective and motivation are clear to a new reader.

## 1. Root problem focus

Pass. The design finds the duplicates the answer key plants and proves it in the demo, which replaces the
current "for the dedupe step to find later" line in `scripts/demo.py`. Non-goals keep the merge write (a
`crm.merge_accounts` ASK in `gtm_guard`) and the rest of `01_revenue_data` out of scope, as `builds/README.md`
lists them. The base-domain key fits the planted data, and the domain shortcut and the recall limit are both
named instead of hidden.

## 2. Did the revisions add scope? (audit of each addition)

| Revision | Responds to | Scope verdict |
| --- | --- | --- |
| `safe` now needs equal names (Kind table) | zoom_out_part1 #1, critic_design #3 | Smaller and safer. It removes a wrong claim and adds no code. |
| Alternatives considered | critic_design #1 | Text only. It confirms the reuse choices (keep `dq_checks` generic, reuse `CheckResult`). |
| `source_ids` must be a JSON object, else `unusable` | critic_design #5 | Justified: survivor choice reads its key count, so parsing it is a trust boundary. |
| `already_merged` count | earlier drafts | Small. See Nit 2. |
| `score()` typed as `dq.CheckResult` | readiness reports | Reuses an existing type instead of adding a new one. Good. |
| `merge_plan()` schema with `applied: False` | critic_design #4 | Small. See Nit 3. |
| Demo data flow (warehouse.db plus answer_key.json, auto-audit, `--only dedupe`) | zoom_out_part1 #2, critic_design #6 | Follows the existing engine-step pattern in `main()` and adds no new mechanism. |
| Files table adds `tests/test_demo.py`, pythonpath/coverage/mypy/Makefile entries | critic_design #2 | Required. Without them Goals 1 and 4 cannot be met. This is completeness, not scope. |

Reuse check: `dq_checks` has no duplicate or grouping helper. `CheckResult` is reused. `warehouse.rows()`
returns `source_ids` as the stored JSON string, so the parsing rule is needed. `hypothesis` is already
pinned in `requirements.txt` and used in `tests/test_gtm_guard.py`. Nothing is reinvented.

## Findings

### 1. Major: the Hypothesis property is false for "any name" (new risk to Goal 4)

- **Affected scope**: Tests, last bullet ("for any base domain ... and any name, an account plus a copy with
  the name re-cased and spaced ... gives exactly one match, of kind `domain_alias`").
- **Rationale**: Names are compared after `casefold()`, but re-casing does not survive casefolding for every
  Unicode character. I checked this: `"ı".upper().casefold() == "ı".casefold()` is `False` (the Turkish
  dotless i), so the copy would be classed `subsidiary` / `needs_review`. Hypothesis's default `text()`
  strategy will find a case like this, and `make test` would fail. It is the same type of error as the
  dotless-domain property the revision already fixed. "Spaced" is also not defined: a leading or trailing
  space is not removed by "collapsing runs of spaces", so it would also break the property.
- **Simplest fix**: limit the name strategy to ASCII letters, digits and single inner spaces. Define
  "spaced" as doubling an existing inner space, which is exactly what the `spelling` plant does. Do not add
  Unicode normalisation to the module: the data does not need it.

### 2. Nit: `already_merged` handling is speculative for this build

- **Affected scope**: Design, "Rows left out"; `Result.already_merged`; one test.
- **Rationale**: `sample_data` always sets `merged_into = None`, and this build never writes it. The branch
  costs about three lines and one test, and it stops merged rows from being proposed again once merges
  exist. It can stay, but the doc should say in one line that the data never exercises it, or the field
  should be dropped until the approved write path lands.

### 3. Nit: `applied: False` is a constant field

- **Affected scope**: Interface, `merge_plan`; the line after the code block.
- **Rationale**: The field never varies in this build. Its stated purpose (a reader cannot mistake the plan
  for merges done) is reasonable and costs one key, so it can stay. A future write path must not reuse
  this file format with `applied` silently flipped.

### 4. Nit: the test bullet contradicts itself

- **Affected scope**: Tests, bullet 6: "Same name, same host but different names on a shared domain:
  `subsidiary` / `needs_review`."
- **Rationale**: It reads as two cases merged into one bullet. Split it into "same name and same host gives
  `spelling` / `safe`" and "different names on a shared domain gives `subsidiary` / `needs_review`", so the
  implementer covers both rows of the Kind table.

### 5. Nit: the label `subsidiary` for unrelated companies on a shared domain

- **Affected scope**: the Kind table and Risks, "Shared domains".
- **Rationale**: Any name mismatch is labelled `subsidiary`, including two unrelated companies on one domain.
  The action (`needs_review`) is correct, but a person reading `merge_plan.json` sees a wrong label. A
  one-line note in the Risks section is enough. A new kind would be scope creep.

### 6. Nit: the demo step trusts that `answer_key.json` exists whenever `warehouse.db` exists

- **Affected scope**: Demo step, items 1-2.
- **Rationale**: The auto-audit rule checks only for `warehouse.db`. A directory holding only the database
  (for example, the engine-refusal test in `tests/test_demo.py` touches an empty `warehouse.db`) would make
  `--only dedupe` crash with `FileNotFoundError` instead of failing closed with exit 1. The simplest fix is
  to check both files in the same condition. When generalising the existing engine-only condition in
  `main()`, the implementer should cover both `engine` and `dedupe`.

## Altitude

The Interface block and the Demo step are code-level, but they sit in the Implementation Plan, where readiness
reviewers asked for exactly this contract. The Design section stays at the level of rules and tables, with no
pseudocode. No altitude problem.

## Remaining Blockers / Majors

- Blockers: none.
- Majors: 1 (the Hypothesis property fails on non-ASCII re-casing and on undefined "spaced"; limit the
  strategy to ASCII and inner-space doubling).
