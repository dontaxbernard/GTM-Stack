# Design Critic Goldfish report: Build 1 duplicate account detection

Mode: REVIEW. Target: /tmp/claude-0/-home-claude/254c313a-3883-524a-be07-ba625b08c6a3/scratchpad/egm/reports/feature_range.md, lines 1-71.
Standard: feature-spec-standard.md. Governing rule: Ponytail, full mode.

Checked against the baseline: the planted data (`sample_data.generate`) matches the Problem table (j % 3 gives 27/27/26; spelling keeps the domain, domain_alias adds `www.`, subsidiary adds `eu.` and " Holdings"). The original always carries 3 source ids and the duplicate 1, and `rng.sample` picks each original at most once, so the survivor rule and the "groups of two" outcome hold on this data. `crm.merge_accounts` is a write in the demo policy and returns ASK (GG6), as the spec says.

## Findings

### 1. Blocker: no Alternatives Considered section (fails the Alternatives Rule)
Affected scope: whole spec, lines 30-64.
The standard says a spec fails if it proposes one path without documented, rejected alternatives. The only trace is one clause on line 37 ("no fuzzy name scoring is needed") and a bare non-goal list on line 63. Recommendation: add a short Alternatives section with a concrete trade-off for each, for example: (a) fuzzy or normalized name matching: rejected because all three planted kinds share a registrable domain, and name scoring adds a threshold to tune plus false positives on generic names; (b) the Public Suffix List now: rejected because it adds a vendored data file or a dependency for `.test` data, and the `shortcut:` note covers when to upgrade; (c) a `dq_checks` check (for example `duplicate_rate`) instead of a build module: say why the merge plan, survivor and kind do not fit the `CheckResult` shape; (d) matching on `source_ids` crm ids: rejected because duplicates carry fresh crm ids. Do not credit any rejection to a maintainer without a link.

### 2. Blocker: `builds/01_revenue_data/dedupe.py` is outside test, coverage, lint and import paths, so Done means 1 and 4 cannot be met as written
Affected scope: lines 24, 28, 32; pyproject.toml, Makefile, scripts/demo.py.
`builds/01_revenue_data/` does not exist yet. `[tool.coverage.run] source = ["packages", "scripts"]`, `mypy packages scripts`, pytest `pythonpath = ["packages", "scripts", "tests"]` and `PYTHONPATH := packages:scripts` all leave out `builds/`. A folder named `01_revenue_data` is also not a valid Python package name, so `scripts/demo.py` cannot `import` it the way it imports `dq_checks` and `sample_data`. The result: the new module would run with 0% measured coverage while `make test` still says 100%, mypy strict would never check it, and the demo step has no import path. Recommendation: either put the module at `packages/dedupe/__init__.py` (or similar), which matches the existing layout and needs no config changes (the smallest change under Ponytail), or list the exact config edits (coverage source, mypy paths, pytest/PYTHONPATH, and how the digit-led folder is loaded). Record the choice in the Alternatives section.

### 3. Major: the `safe` flag is applied to exactly the failure mode the Risks section relies on the flag to catch
Affected scope: lines 48-53 and 68-69.
Line 68 names the main risk as two real companies that share a domain, and says "the review flag and the person's yes are the safeguard". But two accounts with the same host are classified `spelling`, and `spelling` is flagged `safe` (line 52). Shared-domain collisions (free email or hosting domains such as a shared provider domain, or a reseller's domain on several customer rows) all have the same host, so they come out `safe`, not `needs_review`. Only a person's yes stands in the way. Recommendation: either flag `spelling` as `needs_review` when the names differ by more than case and whitespace (one normalized-string compare, no fuzzy scoring), or correct the Risks text to say that same-host collisions are marked `safe` and only a person's yes guards them. Add a negative test with two different names on one domain.

### 4. Major: the merge plan's output contract is not specified
Affected scope: lines 26-27, 41-57.
The spec says the output is "a merge plan for a person to approve" and that bad-input rows are "counted in the result", but it does not define the result: its fields (dup id, survivor id, kind, flag, matched key?), its type (dataclass, dict, the `dup>original:kind` strings), whether it is written to a file under `out/` like `scorecard.json`, and its sort order. Without this, the later "apply merges" step and the reviewer have nothing stable to build on, and the deterministic-output claim (line 45) only covers survivor choice, not output order. Recommendation: give the return shape in two or three lines (for example a sorted list of `(dup_id, survivor_id, kind, flag)` plus `skipped_bad_input: int`), and state whether the demo writes it to `out/merge_plan.json`.

### 5. Major: malformed `source_ids` is not covered by the Bad input rule
Affected scope: lines 43-46, 55-57.
The survivor rule parses `source_ids`, a JSON string column (`warehouse.rows` returns it as text). Empty, `NULL` or non-JSON values would crash the run or skew the survivor choice, and the spec names no behaviour for them. This is input at a trust boundary (CRM import), which Ponytail says never to cut. Recommendation: state that unparseable or missing `source_ids` counts as zero sources (or excludes the row and counts it as bad input), and add a negative test.

### 6. Major: the demo integration is not specified
Affected scope: line 24 ("the demo exits 1"), line 32 ("plus one demo step"); scripts/demo.py.
It does not say whether this is a new `dedupe` step (it would need adding to `steps`, `--only` choices and the module docstring) or an extension of `step_audit` (which already prints the planted duplicate count "for the dedupe step to find later"). It also does not say whether it runs on the generated tables or the warehouse round-trip rows. `step_audit` runs on rows read back from SQLite, and the clean-data run (Done 2) is on the in-memory `generate(plants=False)` tables. Recommendation: name the step, its input (warehouse rows, to match the audit), and that it checks both the planted and clean runs, then replaces the "found later" print line.

### 7. Nit: Kind rule edge cases are not specified
Affected scope: lines 48-49.
"Same host" does not say whether it compares raw or normalized hosts (`Acme.test` vs `acme.test`). "Differ only by a leading `www.`" does not say whether the direction matters (survivor on `www.`, duplicate bare). Neither case appears in the planted data, but both should be stated and covered by a test, because the kind is part of the exact-match string in Done 1.

### 8. Nit: skipped `merged_into` rows are not counted
Affected scope: line 41 compared with lines 55-57.
Bad-input rows are counted "so they are visible", but rows skipped for `merged_into` are not. Also, nothing says what happens when a live row matches a row that is already merged. For consistency, count them too, or say why not.

### 9. Nit: the Risks section has no scalability or real-domain limits
Affected scope: lines 66-70.
The grouping is a single linear pass over a dict, which is fine at 2,000 rows and worth saying in one line. With real domains, the last-two-labels key turns every `.co.uk` account into one `co.uk` group (one survivor, many `subsidiary` members). The `shortcut:` note on line 38 names this, but the Risks section should repeat it next to the shared-domain risk, along with URL-shaped domain values (`https://acme.com/`), which the "no dot" rule does not catch.

## Standard compliance summary
- Problem statement: present (lines 6-19).
- Goals: present as "Done means" (lines 21-28). Non-goals: present (lines 59-64).
- Proposed architecture: present, but the module location, output contract and demo wiring are missing (findings 2, 4, 6).
- Alternatives considered: missing (finding 1, Blocker).
- Risks and mitigations: present but incomplete, and the stated mitigation does not cover the main risk (findings 3, 9).

## Ponytail check
The scope is appropriately small: one module, standard library only, no new dependencies, and the `shortcut:` comment is in the required form. The smallest-change rule argues for placing the module under `packages/` so no build config changes (finding 2). Finding 3's fix is a single comparison, not a new feature.
