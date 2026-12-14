# Build 1: duplicate account detection

Status: revised after EGM review (see the review summary at the end). Governed by Ponytail
(DietrichGebert/ponytail at `ebd8654`, full mode): the smallest change that fully solves the problem, with
every shortcut named in a code comment of the form `shortcut: <the limit>, <when to upgrade>`.

Build 1 in [builds/README.md](../../src/gtm_stack/README.md) is `01_revenue_data`. This spec covers its first
piece, finding duplicate accounts. The rest of that build is listed under "Not in this build".

## Problem

The sample data ([packages/sample_data](../../src/gtm_stack/data/sample_data.py)) plants 80 duplicate
accounts among 2,000 accounts (4%). Its answer key, `answer_key["duplicate_accounts"]`, holds one string per
duplicate in the form `<duplicate account_id>><original account_id>:<kind>`, for example
`acc-d0001>acc-01791:domain_alias`. There are three kinds:

| Kind | What the duplicate looks like | Count at 2,000 |
| --- | --- | --- |
| `spelling` | Same domain, name re-typed (upper case, one extra space) | 27 |
| `domain_alias` | Same name, domain with a `www.` prefix | 27 |
| `subsidiary` | Name plus " Holdings", domain on an `eu.` subdomain | 26 |

A duplicate copies its original's fields but has a new `account_id` and only a CRM id in `source_ids`; the
original has CRM, product and billing ids. Today nothing finds the duplicates: the demo only prints how many
were planted.

## Goals

1. On the planted data, the found pairs equal the answer key exactly: the same 80 strings, so the same
   duplicate, the same surviving original and the same kind. Anything missing or extra fails the demo.
2. On clean data (`generate(plants=False)`, which has no answer key), zero pairs are found.
3. Nothing is written to the warehouse. The output is a merge plan for a person to read.
4. `make test` stays at 100% line and branch coverage with negative tests, ruff and mypy strict.

## Non-goals

- Applying merges (setting `merged_into`). In `gtm_guard`, `crm.merge_accounts` is a write, and writes
  always need a person's yes (the demo's guard step already shows it returning `ASK`). Building that
  approved write path is later work.
- Fuzzy name scoring, contact-level dedupe, cross-source identity resolution, scheduled audits.
- New tools or dependencies. sqlfluff and pandera stay out.

## Design

One module, `builds/01_revenue_data/dedupe.py`, standard library only, and one new demo step.

**Match key.** Two accounts are grouped when their domains have the same base domain: lowercase, trim
whitespace and a trailing dot, then keep the last two dot-separated labels. `eu.alder-labs-0000.test` and
`www.alder-labs-0000.test` both become `alder-labs-0000.test`. All three planted kinds share a base domain,
so no name scoring is needed to find them.
`shortcut: the last two labels are wrong for suffixes like .co.uk; use the Public Suffix List when real
domains arrive.`

**Rows left out.** A row is left out of matching, and counted, when:
- `merged_into` is already set (counted as `already_merged`), or
- its domain is empty, missing or has no dot, or its `source_ids` is not a JSON object (counted as
  `unusable`). A blank key must not pull unrelated accounts into one group.

**Survivor.** In each group, the row whose `source_ids` object has the most keys survives. Ties go to the
lowest `account_id` (plain string order), so the answer is the same on every run. A group of three or more
is handled: every other member points at the survivor.

**Kind and action.** Each duplicate is compared with its survivor. Names are compared after casefolding and
collapsing runs of spaces; hosts after the domain cleanup above.

| Names equal? | Hosts equal? | Kind | Action |
| --- | --- | --- | --- |
| yes | yes | `spelling` | `safe` |
| yes | no | `domain_alias` | `safe` |
| no | either | `subsidiary` | `needs_review` |

`subsidiary` is the answer key's word; here it means "a different name on the same base domain", which
also covers unrelated companies on a shared domain. So `safe` always means "same name and same base
domain". Two different companies that share a domain have
different names and land in `needs_review`, never `safe`. Every action, `safe` included, still needs a
person's yes before any merge.

### Alternatives considered

| Option | Why not |
| --- | --- |
| Fuzzy name matching (edit distance) | More code and a threshold to tune; it misses `subsidiary` (the name grows by a word) and the domain already finds every planted pair. |
| A SQL `GROUP BY` in the warehouse | SQLite and Postgres have no shared, portable way to strip subdomains; the Python rule is clearer and tested once. |
| A `dq_checks.duplicates` check | It needs the survivor and kind logic, which is build-specific; the shared package stays generic. The result still uses `dq_checks.CheckResult`. |
| An outside dedupe library | Not approved, and a few lines of standard library do the job. |

## Risks

- **Shared domains.** Two real companies on one domain are grouped. The table above sends them to
  `needs_review`, and no merge happens without a person's yes.
- **Real-world recall.** The planted data is regular, so passing it proves the mechanism, not recall on
  messy CRM data (missing domains, personal-email domains, renamed companies). Rows without a usable domain
  are counted, not matched, so the gap is visible in the output.
- **Scale.** One pass over the rows and a dictionary of groups: linear in the number of accounts. Fine far
  beyond the sample size.
- **Data exposure.** The merge plan holds only account ids, kinds and actions: no names, domains or
  contact data.

## Implementation Plan

### Files

| File | Change |
| --- | --- |
| `builds/01_revenue_data/dedupe.py` | New: the module below |
| `tests/test_dedupe.py` | New: unit tests and one Hypothesis property |
| `scripts/demo.py` | New `dedupe` step; the audit line "for the dedupe step to find later" is removed |
| `tests/test_demo.py` | The full-demo test checks the dedupe lines; a new test covers a wrong answer key |
| `pyproject.toml` | Add `builds/01_revenue_data` to pytest `pythonpath`, coverage `source`, and mypy `mypy_path` |
| `Makefile` | `PYTHONPATH := packages:scripts:builds/01_revenue_data`; lint runs `mypy packages scripts builds` |

The folder is only a path entry; the module is imported as `dedupe`, so the leading digit is not a problem.

### Interface

```python
@dataclass(frozen=True)
class Match:
    duplicate_id: str
    survivor_id: str
    kind: str    # "spelling" | "domain_alias" | "subsidiary"
    action: str  # "safe" | "needs_review"

    def key(self) -> str:  # same format as the answer key
        return f"{self.duplicate_id}>{self.survivor_id}:{self.kind}"

@dataclass(frozen=True)
class Result:
    matches: tuple[Match, ...]  # sorted by duplicate_id
    already_merged: int
    unusable: int

def base_domain(domain: object) -> str | None:
    """The cleaned last two labels, or None for an empty, non-text or dotless domain."""

def find_duplicates(accounts: Sequence[Mapping[str, Any]]) -> Result: ...

def score(result: Result, answer_key: Sequence[str]) -> dq.CheckResult:
    """CheckResult("duplicates", passed, observed, threshold=0, detail).
    observed = missing + extra (strings in one set and not the other); passed when observed == 0.
    detail = "found F, planted P, M missing, E extra"."""

def merge_plan(result: Result) -> dict[str, Any]:
    """{"matches": [{"duplicate_id", "survivor_id", "kind", "action"}, ...],
        "kinds": {kind: one-line meaning}, "already_merged": int, "unusable": int, "applied": False}"""
```

`applied` is always `False` in this build, so a reader of the file can never mistake it for merges done.

### Demo step

`step_dedupe(out, n_accounts, say)` follows the engine step's pattern:

1. In `main()`, if `dedupe` (or `engine`) is chosen without `audit` and `out/warehouse.db` or
   `out/csv/answer_key.json` is missing, `audit` runs first (the rule the engine step already had).
2. Read `accounts` from `out/warehouse.db` and the answer key from `out/csv/answer_key.json`, both written
   by the audit step.
3. `find_duplicates`, `score`, and write `out/merge_plan.json`.
4. Run `find_duplicates` on `sample_data.generate(n_accounts, plants=False).tables["accounts"]` and
   `score` it against `[]`.
5. Print, then return `score(planted).passed and clean found zero`:
   - `dedupe: found 80 duplicate accounts, planted 80 (27 spelling, 27 domain_alias, 26 subsidiary)`
   - `dedupe: 54 safe, 26 need review; plan written to merge_plan.json (nothing applied)`
   - `dedupe: found exactly the planted duplicates: yes`
   - `dedupe: clean data has no duplicates: yes`

`--only` gains the `dedupe` choice. The demo exits 1 when the step returns `False` (existing behaviour of
`main()`).

### Tests (`tests/test_dedupe.py`)

- 2,000 planted accounts: `{m.key() for m in matches} == set(answer_key)`, and `score` passes.
- Clean data: zero matches, `score(result, [])` passes.
- A wrong answer key (one kind changed, one unknown pair added) fails `score` with 2 missing and 1 extra.
- A group of three: both duplicates point at the survivor.
- A tie on source count: the lowest `account_id` survives.
- Two different names on one shared domain: `subsidiary` / `needs_review`.
- `merged_into` set: left out and counted in `already_merged`.
- Empty, `None`, non-text and dotless domains, and `source_ids` that is not JSON or not an object: left
  out and counted in `unusable`.
- `base_domain` handles upper case, surrounding spaces and a trailing dot.
- `merge_plan` has `applied: False` and no names or domains.
- Hypothesis: for any base domain `<a>.<b>` (lowercase letters and digits) and any name of one to four
  ASCII words, an account plus a copy with the name upper-cased, its spaces doubled and the domain
  `www.`-prefixed gives exactly one match, of kind `domain_alias`, action `safe`. ASCII only, because
  casefolding is not a round trip for every Unicode letter (for example the dotless i).

## EGM review summary

EGM's review steps (stages 5 to 9: zoom out, inventive catalyst, comprehension, design, structural,
style, implementation readiness, codebase details) ran on the first draft with the pinned reviewer files
from google/elephant-goldfish-model at `4693375`, each reviewer in a fresh context. This revision fixes:
the `safe` label on shared domains (now needs equal names); the missing Alternatives section; the merge
plan schema; where the demo step gets its rows and answer key, and `--only dedupe`; the untyped `score`;
the `source_ids` parsing rule; the full file list including `tests/test_demo.py` and the mypy scope; the
false Hypothesis property for dotless domains; the clean-data `KeyError`; and wording ("registrable
domain", "real CRM", "strongest signal", the scorecard claim).

The stage 8 re-check of this revision found no Blockers. It caught a Hypothesis property that would fail on
some Unicode names (now ASCII only) and a crash when `answer_key.json` is missing (the audit now runs first
in that case); both are fixed above. The reviewer reports are in
[reviews/01-duplicate-detection/](reviews/01-duplicate-detection/).
