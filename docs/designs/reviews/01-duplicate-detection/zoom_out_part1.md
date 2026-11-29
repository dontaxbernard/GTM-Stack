# Zoom-Out Goldfish review: 01-duplicate-detection.md

Mode: REVIEW. Persona: Skeptical Architect (Zoom Out). Standard: zoom-out-standard.md.
Target: /home/claude/gtm-stack/docs/designs/01-duplicate-detection.md

## Verdict

Pass with changes. The context is enough to follow the design (section 0 passes): the problem, the oracle (the
answer key), and the Done criteria are all clear. The design is small and stays inside the constraints: one
module, standard library only, no new dependencies, and Hypothesis is already pinned in requirements.txt and
used in tests/test_gtm_guard.py. It reuses `dq_checks.CheckResult` and the existing `gtm_guard` ASK rule
instead of building new ones. It names what it leaves out. Nothing in it is speculative infrastructure:
no caching, no queues, no config, no plugin interface. It has no Blockers. It has two Major gaps: one in
the data flow, and one where the guardrail contradicts the Risks section. Both should be fixed in the doc
before anyone builds it.

## Findings

### 1. Major: the guardrail does not cover the risk it is said to cover
Affected scope: Design > Guardrail (lines 51-53); Design > Kind (48-49); Risks (68-69).

Rationale: the Risks section says domain-only matching can merge two real companies that share a domain,
and that "the review flag and the person's yes are the safeguard". But the review flag is set only for
`subsidiary`. Two different companies on the exact same host would be classified `spelling` (same host),
which means `safe`. So the one false-positive case the doc names gets the safe label, not the review label.
The kinds follow how the generator plants duplicates ("same host" is taken to mean a re-typed name). They
are not based on how confident the match is. The smallest fix needs no new mechanism: (a) mark a
same-host match `safe` only when the normalized names also agree (casefold and collapse whitespace, which
the planted `spelling` rows satisfy), and send everything else to `needs_review`; or (b) rewrite the Risks
line so it does not claim the flag covers this case. Option (a) puts the check where the guardrail already
is. It adds no fuzzy matching and still matches the answer key exactly.

### 2. Major: the data flow for the demo step is not stated
Affected scope: Implementation Plan > Demo and wiring (lines 96-98).

Rationale: the doc says dedupe runs "on the warehouse rows already loaded by the audit step". In
scripts/demo.py each step is a closure that returns only a bool, and `step_audit` does not expose its
rows or its answer key. `--only dedupe` also has to work on its own. The doc does not say (1) where the
rows come from: re-read `out/warehouse.db`, or regenerate; (2) where the answer key comes from. It is
not in the warehouse. It lives in `out/csv/answer_key.json`, or comes from a deterministic
`sample_data.generate`. (3) Whether `--only dedupe` adds `audit` first when `warehouse.db` is missing.
The codebase already has a pattern for all three. `step_engine` re-opens `out/warehouse.db`, and `main`
adds `audit` first when the db is missing. The doc should say it reuses that pattern: rows from
`warehouse.rows(conn, "accounts")`, the answer key from a deterministic `generate(n_accounts)`, and the
same auto-insert guard. The step's clean-data check can reuse `sample_data.generate(..., plants=False)`
in the same way `step_audit` does. That is one sentence in the doc and no new plumbing.

### 3. Nit: the skipped-row count partly repeats existing DQ checks, and the tuple return is awkward
Affected scope: Design > Bad input (55-57); Interface `find_duplicates -> tuple[list[Match], int]` (84-85).

Rationale: the existing suite already reports problems with the domain column. `schema_valid_rate`
requires `domain: str`, and `dq.null_rate(accounts, "domain", ...)` exists. The only new case this
module can see is a domain with no dot. Keeping the count is fine, because the project rule is that
nothing passes silently. But a bare `int` in a tuple is an ad hoc channel. Either return it as part of
the result `CheckResult` detail, or keep the tuple and say once that the demo prints it. Do not add any
more structure than that.

### 4. Nit: survivor selection parses `source_ids` JSON without saying what happens on bad input
Affected scope: Design > Survivor (43-46).

Rationale: in the schema, `source_ids` is a JSON string. Ponytail keeps validation at trust boundaries.
The Bad input section covers domains but not a `source_ids` value that is malformed or not an object.
One line is enough, such as "unparseable source_ids counts as zero sources" or "is skipped and counted".
No new code path beyond that is needed.

### 5. Nit: the lint scope and config changes are listed incompletely
Affected scope: Implementation Plan > Demo and wiring (99-100).

Rationale: the doc adds `builds/01_revenue_data` to pytest `pythonpath`, coverage `source`, `mypy_path`
and Makefile `PYTHONPATH`. The Makefile `lint` target runs `mypy packages scripts`, so the new directory
is type-checked only through demo.py's import. It should be listed explicitly, which is one more word on
that line. This matches the convention in builds/README.md that each build lives under `builds/NN_name`,
and it does not create a new package. That placement is correct and should not move to `packages/`.

### 6. Nit: the merge plan format is not given
Affected scope: Done means #3 (26-27); Demo and wiring (`out/merge_plan.json`, line 97).

Rationale: the merge plan is the build's only deliverable, but its shape is never stated. The smallest
answer is "a JSON list of `asdict(Match)`, sorted by duplicate_id", which follows `SuiteReport.to_json`.
Say that, and do not add a schema or a versioned format.

### 7. Nit: `score` is untyped and placed next to the matcher
Affected scope: Interface (87-88).

Rationale: `matches` has no type (it should be `Sequence[Match]`), and mypy strict will reject it. Putting
`score` in dedupe.py rather than in dq_checks is correct. It is specific to this answer key, and
dq_checks stays generic. Its job is the same as `found_vs_planted` in demo.py, so keep the string-set
comparison inline and simple. It does not need to generalize.

## Checked and fine (no finding)

- Reuse: search found no existing domain normalization, dedupe or matching helper in packages/,
  scripts/ or tests/. The only references are the answer key in sample_data and the placeholder line in
  demo.py. A new module is justified.
- The last-two-labels shortcut carries the required Ponytail `shortcut:` comment and names when to
  upgrade (the Public Suffix List). That is the right call under the no-new-dependencies rule, and it is
  correct for the generator's `<name>.test` domains.
- The Not-in-this-build list (applying merges, fuzzy names, contact dedupe, scheduled audits, sqlfluff
  and pandera) keeps the build at the right size against the broader 01_revenue_data list in
  builds/README.md.
- Altitude: the code-level detail (the dataclass and the test list) is limited to the Implementation
  Plan section. The Design section stays at the level of rules (key, survivor, kind, guardrail). Nothing
  is too detailed for where it sits.
- The Risks section admits that passing on regular planted data proves the mechanism, not real-world
  recall. That is honest and enough.
