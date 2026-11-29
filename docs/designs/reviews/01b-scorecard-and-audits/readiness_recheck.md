# Stage 9 re-check: 01b-scorecard-and-audits.md, draft 2

Reviewer: fresh EGM reviewer applying both Implementation Readiness and Codebase Details (Mode: REVIEW).
Standard: implementation-readiness-standard.md.
Target: `docs/designs/01b-scorecard-and-audits.md` at `b9925a2`. The detailed range is lines 298-364. I also
checked every code reference and format in Design (lines 119-270).

Repo state: while I was reviewing, the implementation landed as `6d95e06` ("Build 1: lead the scorecard ...").
The spec text did not change in that commit. I checked claims about current state against `b9925a2`. I checked
formats and signatures against `6d95e06`, because that commit is now the real code, and I list every place where
the spec and the landed code disagree.

Verdict: no blockers. Every Blocker and Major from draft 1 is closed in the text except one: the phases exist now,
but phase 2 does not leave the build green. The landed code made four choices the spec does not state. Two of them
contradict the spec as written. These are the Majors below. A short draft 3 that writes those choices into the
spec would close all of them.

## What I ran and what holds

- I used a stub `gtm` package in `/tmp/claude-0/egmstub`, with empty `prereg`, `schema` and `util` modules. Command:
  `PYTHONPATH=packages:scripts:builds/01_revenue_data:builds/02_signal_outbound:<stub> pytest tests/test_dq_checks.py
  tests/test_dedupe.py tests/test_demo.py tests/test_audit_workflow.py`. Every test passes except the 2 that need the
  real engine (`read_frontmatter`). `ruff check .` passes. `mypy packages scripts builds` passes.
- Metric numbers (lines 73-84, 131, 146, 149, 332), on the sample's raw tables:
  - 2,080 rows, all of them live.
  - Completeness: `2020 of 2080 rows have all 6 fields`, observed 0.971154. That gives 60 incomplete, which equals
    `len(missing_owner)`.
  - Duplicates: 80 matches, of which 54 are safe and 26 are `needs_review`, for an after-merge rate of 26/2026 = 1.28%.
    There are 26 `:subsidiary` keys, and `dedupe.score` passes.
  - Clean data: 2000 of 2000 complete and 0 matches.
- The 30-seed claim (line 193, seeds 20261101-20261130) reproduces at 2,000 and at 200 accounts. Completeness,
  `score` and the subsidiary count all match the answer key, and the clean run passes on every seed. I also ran
  `--only outbound` and then `--only dedupe` on a warehouse built from each seed. Both pass on all 30 seeds at both
  sizes.
- Values at 200 accounts:
  - completeness: 202 of 208 complete;
  - duplicate rate: 8 of 208;
  - after the safe merges: 2 of 202 = 0.99%, which passes the 1% target;
  - 6 safe merges, 2 `not_sent`.
- References that exist as described: `guard.Policy(reads, writes)`, `guard.Action(...payload_keys)`,
  `guarded(policy, *, audit, approve=None)`, `GuardRefused`, `ListAudit.records`, and rule GG6. A broken approver is
  audited as a deny (`packages/gtm_guard/__init__.py:139-146`). `sample_data.generate(..., seed=SEED, plants=...)`
  and `SEED = 20261129` exist. The Action SHAs at lines 211 and 214 equal `ci.yml` lines 24 and 33. The cron
  comment at line 202 is correct: 14:17 UTC is 06:17 PST and 07:17 PDT. `origin/main` exists.
- Signatures in the spec match the landed code: lines 126, 141, 156, 161, 237, 241, 243 and 244. The to_markdown
  example at lines 171-179 also matches.

## Status of the draft 1 findings

Implementation readiness report (`readiness_impl.md`):

| Finding | Status | Where it closed |
| --- | --- | --- |
| M1 lazy import breaks a test | Closed | lines 292, 341 |
| M2 answer-key count formulas | Closed | lines 162-166 |
| M3 where the dedupe `Result` comes from | Closed | lines 156-160 |
| M4 result fields, empty cases, types | Closed | lines 129-134, 141-150 |
| M5 exact Markdown format | Closed | lines 171-182 (see N6 below for two small gaps) |
| M6 phases and checkpoints | **Open, in a new form** | M1 below |
| M7 new demo lines | Mostly closed | line 261 gives the success line. The failure wording and the return value are still unstated (N2). |
| N1 how `gtm` is blocked | Closed | lines 342-343 (see N3 below on env) |
| N2 MockCRM body, shortcut comments | Closed | lines 241, 323-324 |
| N3 `merge_plan` argument required | Closed | lines 244, 295 |
| N4 summary step when no scorecard | Closed | line 221 |
| N5 builds/README link text, "what was learned" | Open | N7 below |
| N6 text or YAML for the workflow test | Closed | line 321 |

Codebase details report (`readiness_codebase.md`):

| Finding | Status | Where it closed |
| --- | --- | --- |
| 1 Blocker: lazy import breaks `test_demo` | Closed | lines 292, 341 |
| 2 60-day pause | Closed | line 362 |
| 3 failure email recipient | Closed | lines 97-98 |
| 4 `found_vs_planted` formulas | Closed | lines 161-166 |
| 5 200-account "after" row passes | Partly | The output label no longer claims every row fails. Line 338 still gives no 200-account values (N4). |
| 6 "Checks failed" on every good run | Closed | lines 184-187 |
| 7 `gtm` unimportable test | Closed | lines 342-343 |
| 8 Create/Modify file list | Closed | lines 311-321 |
| 9 types and result fields | Closed | lines 126-150 |
| 10 Markdown escaping | Closed | line 181 |
| 11 summary step fallback | Closed | line 221 |
| 12 cron minute | Closed | line 202 |
| 13 "after" completeness | Closed | lines 77, 83-84 |
| 14 README contract, `approve`, literal SHAs | Closed | lines 64-67, 40, 211, 214 |
| 15 `Synced` duplicated | Closed | `sync` now returns a dict (line 243) |
| 16 `merge_plan` call sites | Closed | line 295 |

## New findings

### M1. Major: phase 2 leaves `make test` red
Affected: lines 302-305.

Phase 2 changes `merge_plan(result)` to `merge_plan(result, crm)`. The only production call site is
`scripts/demo.py:168` at `b9925a2`, and phase 3 changes it. In between, phase 2 breaks three things:

- `mypy scripts` fails with a missing argument;
- `tests/test_demo.py::test_full_demo_gives_the_expected_answers` fails with a `TypeError`;
- `tests/test_demo.py::test_dedupe_step_*` fail the same way.

The standard requires every phase to build and test. Fix: in phase 2, update the `step_dedupe` call site to pass
`dedupe.sync(...)`'s result, or move `merge_plan(result, crm)` into phase 3. The landed code arrived in one commit,
so the problem did not show up in practice, but the plan as written fails this check.

### M2. Major: the spec has no outcome for a CRM call that returns False, and the landed code added one
Affected: lines 247, 252-253, 337; code at `builds/01_revenue_data/dedupe.py` (`sync`, `merge_plan`).

The callable type at line 243 returns `bool`, so `merge(...)` can return False without raising. Line 247 allows
only `"written" | "refused"`, and line 253 lists `crm_sync` keys as `written`, `refused` and `not_sent`. The
implementer had to decide what False means. The landed code records `"failed"` and adds a fourth key,
`"crm_sync": {"written", "refused", "failed", "not_sent"}`. `tests/test_demo.py` asserts that four-key dict. The
spec now contradicts the code on both lines. Write `failed` into lines 247, 252-253 and the `sync`/`merge_plan`
test bullets at lines 334-337.

### M3. Major: the audit result line is undefined when only the clean run fails
Affected: lines 184-187.

`FAILED: <the mismatches>` is empty when the answer-key comparisons all match but clean data fails a check. The
same is true when the planted suite unexpectedly passes, which `step_audit` also treats as a failure
(`return not misses and not report.passed and clean.passed`). The landed code appends
`"clean data fails a check"` and joins the parts with `"; "`. It still writes the success line when the planted
suite passes, even though the step then fails. State all three cases:

- mismatches found;
- clean data fails;
- the planted suite passes, which should not be possible.

For each, give the separator, and say whether the line and the step's exit code can disagree. Also state the
separator between the line and the table. The code writes `"\n\n"`, and `tests/test_demo.py` depends on that,
because it reads `card[2] == "## Revenue data quality"`.

### M4. Major: `--seed` breaks a second existing test that the plan does not name
Affected: lines 191, 304, 341; `tests/test_demo.py:45-56` at `b9925a2`.

`test_demo_fails_when_planted_problems_are_missed` replaces `sample_data.generate` with
`wrong_key(n, plants=True)`. Once `step_audit` calls `generate(n_accounts, seed=seed)`, that replacement raises
`TypeError: unexpected keyword argument 'seed'`. The test then errors instead of seeing exit code 1. This is the
same kind of break as the draft 1 Blocker, but the Tests list names only the engine test fix (line 341). The
landed code adds `seed: int = demo.sample_data.SEED` to the replacement. Name that change in the plan.

### N1. Nit: the CRM merge URL and payload keys are not given
Affected: lines 248-249, 336.

"The survivor's merges path" and "the duplicate id, the survivor id and the kind" leave the exact target and the
key names to the implementer. The landed code uses
`f"https://crm.test/v1/accounts/{quote(m.survivor_id, safe='')}/merges"` and
`payload_keys=("duplicate_id", "survivor_id", "kind")`, with the same names in the body.
`tests/test_dedupe.py` asserts `.../acc%2Fa/merges`. Write both into the spec.

### N2. Nit: the dedupe step's failure output and return value are not stated
Affected: lines 258-261, 339.

The spec gives the success line only, and only at 2,000 accounts. It does not say:

- that the proof also requires `len(audit.records) == safe`. "Every CRM audit record a deny" passes when there are
  no records at all;
- what the step prints when the proof fails;
- that `step_dedupe` returns `check.passed and not clean.matches and <proof>`.

The landed code makes all three choices. One of them is a new line,
`dedupe: a merge reached the CRM or was not audited as refused: NO`. Give the f-string,
`f"dedupe: {n} safe merges sent to the CRM: {written} written, {refused} refused without a person's yes"`, and the
failure line.

### N3. Nit: the subprocess test needs `PYTHONPATH` set explicitly
Affected: lines 342-343.

CI runs `python -m pytest` directly (`ci.yml`, "Tests with 100% coverage"), not through `make`. The Makefile's
`export PYTHONPATH` therefore does not reach the subprocess. pytest's `pythonpath` setting changes only
`sys.path` in the parent process. The subprocess also needs `--out` pointed at `tmp_path`, so it does not write into
the repo's `out/`. The landed test does both. State both.

### N4. Nit: the 200-account expected values are not in the Tests list
Affected: line 338.

"Prints the new rows" does not give the exact strings that `test_demo.py` asserts. At 200 accounts:

- the completeness row is `FAIL`, `202 of 208 rows have all 6 fields`;
- the duplicate rate row is `FAIL`, `8 duplicates in 208 live accounts`;
- the after row is `pass`, `2 duplicates in 202 live accounts after 6 safe merges`;
- the merge line reads `6 safe merges ... 0 written, 6 refused`;
- `crm_sync` has `not_sent: 2`.

These are reproduced above. The after row passing at this size is worth one sentence, because Goal 1 and the
metric section describe the 2,000-account case only.

### N5. Nit: small unstated names and placement
Affected: lines 129-134, 156-158, 191.

- The six completeness columns get no constant name. The code uses `CRM_FIELDS`.
- The spec does not say that `MIN_COMPLETE`, `MAX_DUPLICATE_RATE` and the six-field constant live in
  `scripts/demo.py`.
- `step_audit` gains a `seed` parameter. The code adds `seed: int = sample_data.SEED` as its fourth argument.

Line 191 also says "Only the audit step uses it". In a full `make demo --seed N` run, the dedupe and outbound
steps read the seeded warehouse and answer key, while their own clean runs use the default seed. Both still pass
on all 30 seeds, as checked above. Say this so a reader does not think those steps ignore the seed.

### N6. Nit: two small Markdown format gaps
Affected: lines 181-182.

- The rule for `\r` is not stated. The code turns `\r` into a space, as it does with `\n`.
- "An empty suite gives ... the header row only" reads as if the `| --- |` separator row is left out. The code
  keeps the separator.
- The output ends with a trailing newline after the last row. This matters because the file is appended to
  `$GITHUB_STEP_SUMMARY`.

Say all three.

### N7. Nit: README content still partly left to the implementer (carried from draft 1 N5)
Affected: lines 263-270, 319.

Section 7 gives "How to run", "Why this and not X" and the engine connection. It gives no content for these
contract items, which the implementer has to write:

- "What was learned";
- the diagram;
- the internal customer;
- the metric section.

The `builds/README.md` link text is also not given. The landed code copies item 2's "See [its README](...)" form.

### N8. Nit: Goal 2 says "each new number", but the rate values themselves are not compared
Affected: lines 90-93, 161-166.

The comparisons check match counts, and `dedupe.score` checks the matches one by one. Neither checks the
`observed` value of either duplicate-rate row. A wrong denominator in `duplicate_rates` would pass the audit step.
Only `test_duplicate_rates_now_and_after_the_safe_merges` in `tests/test_dedupe.py` would catch it. This is
acceptable, but Goal 2 should say "each new count".
