# Build 1: duplicate account detection

Status: draft for review. Governed by Ponytail (DietrichGebert/ponytail at `ebd8654`, full mode): the
smallest change that fully solves the problem.

## Problem

The sample data plants 80 duplicate accounts in 2,000 (4%), with an answer key in
`answer_key["duplicate_accounts"]`, one entry per duplicate in the form `dup_id>original_id:kind`. There are
three kinds, matching how duplicates show up in a real CRM:

| Kind | What the duplicate looks like | Count at 2,000 |
| --- | --- | --- |
| `spelling` | Same domain, name re-typed (case, extra space) | 27 |
| `domain_alias` | Same name, domain with a `www.` prefix | 27 |
| `subsidiary` | Name plus " Holdings", domain on an `eu.` subdomain | 26 |

Today nothing finds them: the demo only prints the planted count. Build 1 must find exactly these 80, with
the right kind and the right surviving record, and find none in clean data.

## Done means

1. On the planted data, the found pairs equal the answer key exactly (same 80 `dup>original:kind` strings).
   Precision and recall are both 1.0, and the demo exits 1 if they are not.
2. On clean data (`plants=False`), zero pairs are found.
3. Nothing is written to the warehouse. The output is a merge plan for a person to approve; merges already
   need a person's yes in `gtm_guard` (`crm.merge_accounts` is a write, so it is `ASK`).
4. `make test` stays at 100% line and branch coverage, with negative tests, ruff and mypy strict.

## Design

One module, `builds/01_revenue_data/dedupe.py`, standard library only, plus one demo step.

**Match key.** Two accounts are the same company when their domains reduce to the same registrable domain:
lowercase, trim whitespace and a trailing dot, then keep the last two labels (`eu.alder-labs-0000.test` and
`www.alder-labs-0000.test` both become `alder-labs-0000.test`). Domain is the strongest identity signal a
CRM has, and all three planted kinds share it, so no fuzzy name scoring is needed.
`shortcut: last-two-labels is wrong for multi-part suffixes like .co.uk; use the Public Suffix List when real
domains arrive.`

**Skipped rows.** Accounts that already have `merged_into` set are left out (they are already resolved).

**Survivor.** In each group, the record with the most source systems in `source_ids` survives (the original
carries CRM, product and billing ids; a duplicate carries only a CRM id). Ties go to the lowest
`account_id`, so the answer is the same on every run. Groups larger than two are handled: every other member
points at the survivor.

**Kind.** Compared against the survivor: same host → `spelling`; hosts differ only by a leading `www.` →
`domain_alias`; anything else → `subsidiary`.

**Guardrail.** A `subsidiary` match is flagged `needs_review` in the plan, because a subsidiary can be a
separate customer with its own contract. `spelling` and `domain_alias` are flagged `safe`. Both still need a
person's yes before any merge (unchanged `gtm_guard` rule).

**Bad input.** A row with an empty or missing domain, or a domain with no dot, is never matched (a blank key
must not pull unrelated accounts into one group). Such rows are counted in the result so they are visible,
not silently dropped.

## Not in this build (named, not built)

- Applying merges (setting `merged_into`). The plan is the output; applying it waits for an approved write
  path.
- Fuzzy name matching, contact-level dedupe, cross-source identity resolution, scheduled audits.
- New tools or dependencies: none. sqlfluff and pandera stay out.

## Risks

- Domain-only matching will merge two real companies that share a domain (for example, a shared
  hosting domain). The data here cannot have that; the review flag and the person's yes are the safeguard.
- The planted data is regular, so passing it proves the mechanism, not real-world recall.

## Implementation Plan

### Interface

```python
@dataclass(frozen=True)
class Match:
    duplicate_id: str
    survivor_id: str
    kind: str        # "spelling" | "domain_alias" | "subsidiary"
    action: str      # "safe" | "needs_review"

def find_duplicates(accounts: Sequence[Mapping[str, Any]]) -> tuple[list[Match], int]:
    """Matches sorted by duplicate_id, and the count of rows skipped for an unusable domain."""

def score(matches, answer_key: Sequence[str]) -> dq.CheckResult:
    """Exact comparison with the answer key; passes only when found == planted."""
```

`score` returns the existing `dq_checks.CheckResult`, so the result shows on the same scorecard as the
other checks.

### Demo and wiring

- `scripts/demo.py` gets a `dedupe` step (and `--only dedupe`): run on the warehouse rows already loaded by
  the audit step, print found vs planted by kind, check clean data finds zero, and write
  `out/merge_plan.json`. The audit step's "for the dedupe step to find later" line goes.
- `pyproject.toml` (pytest `pythonpath`, coverage `source`, mypy path) and the `Makefile` `PYTHONPATH` get
  `builds/01_revenue_data`.
- Tests in `tests/test_dedupe.py`: the exact answer-key match at 2,000 accounts, clean data, groups of
  three, ties, already-merged rows, blank and dotless domains, case and trailing-dot handling, a
  wrong answer key failing `score`, and a Hypothesis property: renaming or `www.`-prefixing any account
  never changes which group it lands in.
