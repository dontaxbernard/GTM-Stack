# Comprehension review: 01b-scorecard-and-audits.md

Reviewer: Comprehension Goldfish (EGM), Mode: REVIEW. No document standard. Only the target document was read.
FeatureRange: lines 1-205. DetailedRange: lines 206-239.

## What this proposes

Finish Build 1 by adding five things. First, two new headline checks on live accounts at the top of the
data-quality scorecard: completeness (share of accounts with all six CRM fields filled, target at least 98%)
and duplicate rate (share of live accounts matched as duplicates, target at most 1%), plus the duplicate rate
recomputed on a copy where the `safe` merges have been applied. Second, a Markdown copy of the scorecard, and a
daily (and on-demand) GitHub Actions job that runs the audit with read-only access and no secrets and puts that
Markdown on the run's summary page. A failed run is the alert. Third, each `safe` merge is sent to a mock CRM
as a declared write through `gtm_guard`. With no approver, every write is refused and audited, nothing is
written, and the merge plan records the counts and stays `applied: false`. Fourth, a README for
`builds/01_revenue_data/`. Fifth, one import in `scripts/demo.py` moves inside a function so the audit can run
without the engine installed.

## How the existing system works, per this document

A seeded SQLite warehouse with a 9-table model holds a 2,000-account sample into which 80 duplicate accounts
and 60 owner-less accounts are planted. An answer key records what was planted. `scripts/demo.py` runs steps
(among them `audit`, `dedupe` and `step_engine`). The audit step runs a `dq_suite` of six checks, compares what
it found with the planted problems (`found_vs_planted`), and writes `out/scorecard.html` and a JSON file. PR 2
added `dedupe.find_duplicates`, which labels each match `safe` (same name) or `needs_review` (different name,
same base domain), and writes a merge plan that is never applied. `engine_link` loads data read-only through
"the engine" and refuses a tampered plan. `gtm_guard` is a shared fail-closed wrapper for outside calls that
audits every decision and refuses declared writes (rule GG6) unless a person approves. Build 2 already uses it
for a CRM sync.

## Findings

### 1. Major: when a red run happens, and on which data set, is not explained
- Scope: Primary metric (lines 52-54), Goal 2 (lines 60-62), Design 4 (lines 150-151), Design 3 (lines 112-114).
- The planted sample misses both targets on purpose (97.1% < 98%, 3.8% > 1%), so the new `completeness` and
  `duplicate_rate` rows fail on the planted run. Line 150 says `make audit` exits non-zero only "when a planted
  problem is missed or clean data fails a check". A reader has to work out that (a) the audit runs on two data
  sets, planted and clean, (b) a failing check on planted data is the expected result and does not turn the run
  red, and (c) "clean data" is a second generated sample. None of these is stated. It is also not said whether
  the scorecard written to the summary page is the planted run, the clean run, or both. A daily reader who sees
  red rows on a green run will not know whether to act.

### 2. Major: "the answer key" and its entries are undefined
- Scope: Goal 2 (lines 60-62), Design 3 (`found_vs_planted`, line 113), Tests (lines 227-228, 233-234).
- `missing_owner`, `duplicate_accounts` and `subsidiary` entries are used as if the reader knows the key's
  shape. The document never says what the answer key is, where it lives, or what a `subsidiary` entry is. The
  reader has to infer from the numbers (26 left after merges, 26 needing review) that every `subsidiary` entry
  is a `needs_review` match and nothing else. If that equality is the intended invariant, state it.

### 3. Major: "the engine" is never defined
- Scope: line 9 ("the engine's own seal check"), Design 4 (lines 148-150), Alternatives (line 193), Risks
  (line 204), Tests (line 234, "`gtm` unimportable"), README (line 184).
- The engine is central to the import change and to the "no token" argument, but the document does not say
  what it is, where it comes from, or why it needs a token to install. "Seal check" is also undefined.
  `gtm` in line 234 appears to be the engine's package name; that link is not stated, so the test reads as
  referring to something new.

### 4. Major: `make audit` is used but its origin is not stated
- Scope: Design 4 (line 142, `make audit PY=python`), Design 6 (line 182), Implementation Plan Files (lines 208-218).
- The workflow and README depend on a `make audit` target. The Files list does not include a Makefile, so
  either the target already exists (not said) or a change is missing from the plan. `PY=python` is not
  explained (presumably overriding a default interpreter path such as a virtualenv). It is also not said how
  `make audit` relates to `scripts/demo.py --only audit`.

### 5. Major: "the README contract" is referenced but not given
- Scope: Problem item 4 (line 39), Goal 6 (line 69), Design 6 (lines 181-184).
- Goal 6 is a pass/fail requirement against a contract the document does not define or link. Design 6 lists
  README sections, but does not say that this list is the contract, so a reader cannot check Goal 6.

### 6. Nit: "Ponytail" and "full mode" are unlinked
- Scope: line 3.
- `DietrichGebert/ponytail at ebd8654` reads like a GitHub repo and commit, but there is no link, and "full
  mode" is not explained. The one-line gloss that follows is enough to follow the rule, so this is minor.

### 7. Nit: guard API pieces are used without explanation
- Scope: Design 5 (lines 159-177), Tests (line 229).
- The fifth positional argument of `Action(...)` (`("duplicate_id", "survivor_id", "kind")`) is not named;
  it looks like the declared body fields. "Approver" is introduced as a parameter ("no approver", "a broken
  approver is a no") without saying what it is (a callable that asks a person?) or how a person gives a yes in
  the demo. `audit=audit` refers to an audit sink not described. `guard.Policy(reads={}, writes=...)` shape is
  readable but its meaning (allow-list per system) is assumed.

### 8. Nit: `duplicate_rate` call omits a required argument
- Scope: Design 2 (lines 101, 108).
- The signature makes `max_rate` keyword-only with no default, but the "after" example call passes only
  `name`. Section 3 supplies `max 0.01`, so the intent is recoverable, but the example as written would not run.

### 9. Nit: existing pieces named without description
- Scope: lines 7-11, 33, 112-117.
- The six existing checks are not listed (only `null_rate:owner_id` is named, at line 194). `Result`,
  `CheckResult`, `Row`, `dq_suite` and the demo steps are used by name only. "Build 2's CRM sync", Build 3 and
  Build 5 are referenced for precedent and future scope without a link. Each is guessable from context.

### 10. Nit: a merge-plan property appears only in tests
- Scope: Tests, `merge_plan` (line 232).
- "still holds no names or domains" states an existing privacy property of the merge plan that the Design
  section never mentions. Say in Design 5 that `crm_sync` adds counts only, to keep that property.
