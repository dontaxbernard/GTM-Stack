# Zoom-out review, part 2: Inventive Catalyst (Mode: REVIEW)

Target: `docs/designs/01b-scorecard-and-audits.md` (draft 1).
Baseline read: `01-duplicate-detection.md`, `dedupe.py`, `dq_checks/__init__.py`, `scripts/demo.py`,
`ci.yml`, `Makefile`, `gtm_guard/__init__.py`, `sample_data/__init__.py`, owner's plan sections 7-9.

## Where the design is already balanced

- **Audit without the engine token.** The contradiction "the audit runs in a scheduled job" against "the
  demo imports the private engine" is resolved, not compromised: moving the `engine_link` import into
  `step_engine` takes the engine out of the audit path, and the secret stays in `ci.yml` only. I checked the
  import chain: `warehouse/__init__.py`, `dq_checks`, `eval_harness`, `outbound` and `dedupe` use only the
  standard library and repo packages; only `warehouse/engine_link.py` imports `gtm`. So the move is enough.
- **Guarded merges with no approver.** Showing the guardrail by refusing every write is the policy (GG6),
  not a trade-off. The approver-yes path is covered in tests.
- **Completeness as one number.** `null_rate:owner_id` already gives the per-field view. No compromise.

## Findings

### 1. The daily schedule re-runs a result CI already proved

1. **Severity**: Major
2. **Affected Scope**: Problem item 2, Goal 3, Design section 4, the first Risks row.
3. **False Compromise**: The spec says the schedule catches "a check that silently stops working". But
   the plan's standard 9.1 makes the demo deterministic ("identical numbers on any machine"), the schedule
   runs only on the default branch, and `ci.yml` already runs `make demo` (which includes the audit) on
   every push to `main`. So each daily run audits the same seed with the same code CI just tested. It can
   only go red when the runner image or Python 3.13 patch release changes. The spec accepts "we have no live
   data until Build 3" as a reason for a schedule that adds almost nothing, and the text claims more than the
   job does.
4. **Proposed Resolution**: Dynamics. `sample_data.generate` already takes `seed`. Add a `--seed` option to
   `scripts/demo.py` (default `sample_data.SEED`, so `make demo` and CI stay deterministic). In the
   workflow, pass the date: `make audit PY=python ARGS="--seed $(date -u +%Y%m%d)"` or similar, and print the
   seed on the summary page. The answer-key comparisons (Goal 2) do not depend on the seed. That turns the
   daily run into a fresh test, once a day, that every check finds exactly what was planted on data nobody
   has seen before. That is what "a check silently stops working" needs. If the owner wants no new flag
   (Ponytail), the zero-work option is to keep the YAML as written and change the text: say the job is a
   toolchain-drift canary, and drop the claim that it catches broken checks.
5. **Secondary Liabilities**: The scheduled run is no longer byte-identical to CI. A red run may come from
   an unlucky seed (for example, a generated name collision that the matcher reads as a planted
   duplicate). That would be a real bug, but it has to be reproduced from the printed seed, which adds a
   small triage step. One new CLI flag plus a test for it. The metric table's numbers (97.1%, 3.8%, ...)
   hold only for the default seed. The README must say so.

### 2. The merge plan records counts, not which merges reached the CRM

1. **Severity**: Major
2. **Affected Scope**: Goal 5, Design section 5 (`Synced`, `sync`, `merge_plan(result, synced)`).
3. **False Compromise**: `Synced` is two integers and the plan "keeps `applied: false`". That is true in the
   demo (no approver, 0 written). But `sync` and `merge_plan` are general functions, and the tests cover
   "an approver's yes writes each safe merge". With an approver, say 30 yes and 24 no, the plan says
   `written: 30, refused: 24, applied: false`. It does not say which 30 merges are now in the CRM, and
   `applied: false` is then wrong. The person who applies merges later (the Non-goals hand them that job)
   cannot tell which ones are done. Also, `sync` catches only `GuardRefused`. If the CRM call raises
   anything else partway through, the loop stops, some merges have been written, and no `crm_sync` is
   recorded at all. Keeping the record small cost the plan its job as the hand-off record.
4. **Proposed Resolution**: Blessing in Disguise. Treat each refusal as data, not just a count. Make `Synced`
   hold ids (`written: tuple[str, ...]`, `refused: tuple[str, ...]`), and have `merge_plan` write each match's
   outcome (`"crm": "written" | "refused" | "not_sent"` for `needs_review`). The counts in `crm_sync` are then
   derived, and `applied` becomes true only for matches that were written. The plan becomes the person's work
   queue: the refused safe merges are listed, and so are the review cases. For errors other than
   `GuardRefused`, do one of these and say which: stop, and still return the partial `Synced` so the plan
   records what was written; or name it as a `shortcut:` to Build 3. Retry and dead-letter stay out of scope.
5. **Secondary Liabilities**: The plan gets one short field per match (ids only, so the "no names or domains"
   rule still holds). `applied` changes from one fixed flag to a value per match, so the existing
   `merge_plan` tests change. A few more test cases are needed (mixed yes/no approver, CRM raising mid-run).

### 3. A second scorecard renderer only to fill the summary page

1. **Severity**: Nit
2. **Affected Scope**: Design section 3 (`SuiteReport.to_markdown`, `out/scorecard.md`), the second Risks row.
3. **False Compromise**: The spec assumes the summary page needs Markdown, so it adds a second renderer,
   a second escaping path (`|`, newlines) and their tests. GitHub's job summary is GitHub-flavored Markdown,
   and GFM allows HTML tables (sanitized). `to_html()` already escapes `detail` with `html.escape`.
4. **Proposed Resolution**: Extraction. Split the `<h1>`/verdict/`<table>` part of `to_html()` into one
   function (for example `to_html_fragment()`). `to_html()` wraps it in the doctype and `<style>`, and the
   workflow appends the fragment to `$GITHUB_STEP_SUMMARY`. That leaves one escaping path, which is already
   tested. Before choosing this, try it once: GitHub's rendering of raw HTML in summaries is not something
   CI here can test. If it renders badly, keep `to_markdown` as written.
5. **Secondary Liabilities**: The summary loses the red/green colours (the sanitizer strips `style`). It
   depends on GitHub's HTML allow-list, which can change without notice. It adds one more public method in
   place of `to_markdown`, so the saving is the escaping code and its tests, not a method.

### 4. The 60-day pause may not apply to this repo

1. **Severity**: Nit
2. **Affected Scope**: Design section 4 (last sentence), the third Risks row, README item.
3. **False Compromise**: The spec treats "schedules pause after 60 days with no repo activity" as a fixed
   limit and adds a README note and a risk row. GitHub's documentation states this rule for public
   repositories. The owner's plan (section "Repo") makes `gtm-stack` private, and the spec's own fourth risk
   row assumes a private repo.
4. **Proposed Resolution**: No pattern needed; removing the work is the fix. Check the current GitHub docs.
   If the rule is still public-only, delete the risk row and the README note, or keep one line saying it
   applies if the repo is made public (a portfolio repo may be made public later).
5. **Secondary Liabilities**: If the repo is made public later and nobody remembers, the schedule pauses
   silently. A one-line `shortcut:` comment in `audit.yml` covers that.

### 5. `setup-python` may be an unneeded step in the audit job

1. **Severity**: Nit
2. **Affected Scope**: Design section 4, the workflow YAML.
3. **False Compromise**: The job installs nothing, yet it copies `setup-python` from `ci.yml`. `ci.yml` needs
   it for the 3.11-3.13 matrix and the pip cache; the audit needs neither. `ubuntu-latest` ships a
   `python3` inside the tested range.
4. **Proposed Resolution**: Cheap Dispensables. Drop the step and run `make audit PY=python3` on the runner's
   own interpreter. That is one fewer Action reference to pin and keep in step with `ci.yml`, and one less
   assertion in `tests/test_audit_workflow.py`.
5. **Secondary Liabilities**: The Python version follows the runner image. A future image could ship a
   version outside the CI matrix. A red run from that would be a real compatibility signal, but nobody
   chose it, so the version in use should be printed in the summary. If the owner wants a pinned version,
   keep the step. It is not a new Action.
