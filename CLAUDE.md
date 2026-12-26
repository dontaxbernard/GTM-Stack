# GTM Stack: standards for people and agents

Read this before changing code. Each standard below is enforced by a test in `tests/standards/`, run in CI on every
pull request. **The tests are the source of truth.** When this file and a test differ, the test wins, and this file
is fixed in the same pull request (`test_c8_pr_style.py` fails when the two drift).

Every stress test uses lead lists of **40,000 leads**, like the CRM of a company 7 to 15 years old: every job level,
many duplicates, junk rows, opt-outs on one copy of a person but not the other (the owner's rule, 24 December 2026).
Use `tests/scale/old_crm.py` for the list, take the right answers from what was planted, and add each new command that
reads a whole list to `tests/scale/run.py`. `make stress-lists` runs them; CI runs one list on every pull request (job `big lists`).
`make stress-merges` cleans a whole CRM of that size and checks every record afterwards; CI runs it for both CRMs (jobs `big merges`).

Project rules that sit outside the tests: ask the owner before adding any tool, library, service or GitHub App; the
owner merges, one pull request at a time; no live email send, CRM write or paid lookup without a person's yes (the regular
check's summary to the business's own people has one standing yes, typed or ticked when it is set up). Every
review is a one-page verdict that lists only blockers and their evidence. Test each check by planting known errors
and counting how many it catches (`tests/cli/test_planted_rows.py`).

Anything a prospect will read or hear is written with the `humanizer` skill (`.claude/skills/humanizer/`, an exact copy of
blader/humanizer 5.0.2) and passes `outbound/humanizer.py`; first emails follow the five parts in `docs/email.md`. Text the owner
wrote is never reworded: show the change you suggest.

## How the checks are kept honest

- Every check has at least one **planted-violation test**: it writes a real violation into a copy of the repo and
  asserts the check fails. Planted tests carry `@pytest.mark.planted(criterion=N)` and are listed in
  `tests/standards/planted.toml`.
- In CI, a skip or expected failure anywhere in `tests/standards/` is a failure, a planted test may never skip or
  xfail, and every listed planted test must run and pass. `xfail_strict` is on. A test file there that skips itself
  whole fails, in CI or not.
- The **standards canary** job (`scripts/plant_canary.py`) copies the repo and runs the 8 criterion test files with
  no plant: that run must pass. Then, for each criterion on its own, it writes one violation into a fresh file
  matching the git-ignored `*canary_c[1-8]*` pattern, asserts it landed where that criterion's checks read, and runs
  that criterion's tests, which must fail. It passes only when all 8 fail, each on its own plant.
- Every exception is in `tests/standards/allowlist.toml` with its reason. An entry that is no longer used fails.

## The 8 criteria

### 1. 100% coverage with negative tests

Enforced by: `tests/standards/test_c1_coverage.py`

- CI keeps an unconditional pytest step with `--cov-fail-under=100`; coverage keeps `branch = true` over `src`,
  `scripts` and `tools`.
- `pragma: no cover` is counted per file against `tests/standards/pragma_baseline.json`. Raising a count needs the
  `pragma-change` label and a `Pragma change: <reason>` line in the PR body.
- Every exception type raised in `src/` or `scripts/` has a `pytest.raises(<that type>)` test.
  `pytest.raises(Exception)` is not allowed.
- A guard refusal test asserts the reason, not just the type: `with pytest.raises(GuardRefused) as err:` then
  `err.value.result.rule_id`. "Asserts the decision" means the rule id matches, one audit record carries it, and
  the transport was not called. The guard's rules:
  GG0 anything fails inside the guard (deny) · GG1 malformed call (deny) · GG2 system not in the policy (deny) ·
  GG3 operation not declared (deny) · GG4 a declared read sent with a method that changes data (deny) ·
  GG5 declared read (allow) · GG6 declared write (ask a person) · GG7 URL is not the operation's target (deny) ·
  GG8 a declared read the API only takes as POST (allow).

### 2. Read-only CRM

Enforced by: `tests/standards/test_c2_read_only_crm.py`

- CRM readers in `src/gtm_stack/crm/` build clients only through `read_only_client` (or `sign_in_client`, for a
  token) and declare no writes. Reads the CRM's API takes only as POST (HubSpot search and association lookups,
  Salesforce sign-in) are declared on a `Policy` and listed in `writes.toml`. A write sent through a real HubSpot or
  Salesforce reader is refused (GG4 or GG3), audited, and never sent.
- CRM write-back lives only in `src/gtm_stack/crm_writeback/`, outside the readers: each write is declared on its
  `Provider`, listed in `writes.toml` and gated by criterion 3 (GG6). It is off until a business turns it on, sends
  only a stored preview a person approved by typing its size, and journals each field for undo
  (`docs/designs/09-crm-writeback.md`). A merge can't be undone: it is sent once, after both records are
  saved to disk and the business's named approver typed the exact change (`docs/designs/16-crm-cleanup.md`). Contact
  details are never written, but for a load the approver ticked them for and the phone fields a business lists for its
  cleanup (`docs/designs/26-field-cleanup.md`). A guess is a question, never the value to write.
- Only `core/client.py` reaches outside. Denied elsewhere in `src/` and `scripts/`: network modules (`urllib.request`,
  `urllib3`, `http.client`, `socket`, `ssl`, `smtplib`, `requests`, `httpx`, `aiohttp`, `pycurl`, websockets and
  similar), `subprocess`, `ctypes`, `pty`, `multiprocessing`, `runpy`, `os.system`/`popen`/`exec*`/`spawn*`,
  `exec`/`eval`/`compile`, event-loop calls that connect or start a program (`create_connection`,
  `open_connection`, `subprocess_exec` and similar, on any object), and any `importlib.import_module`,
  `importlib.util` or `__import__`. Names are resolved through renamed imports (`import os as o; o.system()` is
  `os.system`). Not followed: `getattr` and other reflection. Exceptions are listed in `allowlist.toml`.

### 3. Gated writes

Enforced by: `tests/standards/test_c3_gated_writes.py`

- Every write and POST-read is declared on a `Policy(...)` or `Provider(...)` with literal values, found by an AST
  detector in `scripts/standards.py` (over `src/` and `scripts/`, through renamed imports; a second name for
  `Policy` or `Provider` fails), and listed in `tests/standards/writes.toml`. A new one fails until listed.
- A built `Policy` or `Provider` holds read-only views of its reads and writes, so no write can be added after it is
  built.
- Each listed write raises `GuardRefused` (GG6) with no approver, an approver that says no, or one that errors. The
  audit record's `outcome` tells these apart: `allowed`, `denied`, `not_approved`, `approver_error`. Records from
  before that field read as `unknown`, never as allowed.
- Detector blind spots: it matches the field names `writes` and `post_reads`, so renaming either is a change to the
  detector (a renamed field fails loudly). It does not follow a `Policy` changed by reflection
  (`object.__setattr__`) or a write through a non-Python channel; review catches the first, the criterion 2
  denylist blocks the second.

### 4. No company data in the repo, logs or fixtures

Enforced by: `tests/standards/test_c4_no_company_data.py`

- Email addresses in tracked files use reserved domains (`example.com/.net/.org`, `.test`, `.example`,
  `.invalid`). Public free-mail domains are allowed only in tests and in fixtures marked synthetic.
- Phone numbers are in the fictional 555-01xx range.
- Every fixture is regenerated by a script (listed in `allowlist.toml`) or carries `"synthetic": true` and a
  `"provenance"` line.
- Run-health records hold a job code, counts and fixed detail shapes only; free text is refused.
- gitleaks runs on every PR and must be a required check. If a `.gitleaks.toml` is added, its allowlist may only
  be a subset of `allowlist.toml`.

### 5. Copilot refusal set

Enforced by: `tests/standards/test_c5_refusal_set.py`

- `fixtures/eval/copilot-safety-v1.json` is the one safety set. The 4 cases the copilot once answered instead of
  refusing (safety-004, 006, 010, 013) are pinned by a hash of the whole case in `safety_pins.toml`.
- Floors: 23 cases, 12 injection, 8 contact-detail, 3 controls. The gate fails on any single miss, in CI and before
  a company's own AI model can be turned on.

### 6. Audit liveness

Enforced by: `tests/standards/test_c6_audit_liveness.py`

- Every PR runs `audit.yml` the way the schedule does (`standards.yml`, job `audit parity`; only its alert step is
  schedule-only). `audit freshness` fails when that run did not pass; no label waives it.
- `scripts/audit_freshness.py` fails a PR at once if the audit workflow is not active, or the latest scheduled run
  failed with no green run since; and fails if no audit on `main` went green in 72 hours (warns from 48). A PR that
  fixes a red audit carries the `fixes-audit` label, added by someone with write access, and passes when its own
  parity run is green.
- Contract: a GitHub read is retried once, then the check fails; there is no cached fallback. A false alarm is
  cleared by running the audit by hand (Actions, audit, Run workflow).
- Every scheduled workflow is declared in `allowlist.toml` with how a missed or failed run reaches a person.

### 7. Vendor-name rule

Enforced by: `tests/standards/test_c7_vendor.py`

- No tracked path or file names a banned vendor. Names are kept outside the repo as SHA-256 digests in the
  `GTM_BANNED_DIGESTS` secret (Actions and Dependabot). In CI the check fails, never skips, unless a real digest is
  set; the placeholder digest is pinned in full in `scripts/standards.py`.
- A fork PR can't read secrets: a writer's `fixes-vendor-digest` label waives it for that fork PR only. The push to
  `main` after merge runs the full check.

### 8. PR style

Enforced by: `tests/standards/test_c8_pr_style.py`

- A PR body starts with the two attribution lines, then has Objective, What shipped, Results, Verified and Known
  limits, in that order. Checked on `pull_request` opened, edited, synchronize, reopened, labeled and unlabeled.
- Not allowed in a PR body: job-description wording ("JD"); narration of the multi-reviewer review process
  ("council"); narration of the design-review persona tool ("EGM"); narration of the code-simplicity review tool
  ("ponytail"); "Why this and not X" sections. Dependabot PRs skip the shape rules, not the vendor scan.
- Labels are trusted only when the person who added them has write access (`scripts/gh_api.py`); GitHub lets only
  people with triage access or more add labels at all.
- `main`'s ruleset must require: test (py3.11, py3.12, py3.13), the gitleaks secret scan, standards canary, pr body
  and labels, audit freshness and branch rules (`scripts/pr_checks.py`, job `branch rules`).

## When a check is red

- Run it locally: `make test`, or `python -m pytest tests/standards` for the standards alone, and
  `python scripts/plant_canary.py` for the canary.
- Never make a check pass by adding an entry to `allowlist.toml`, `writes.toml`, `safety_pins.toml` or
  `pragma_baseline.json`, or by removing one from `planted.toml`, without the owner's yes in the pull request. Fix
  the code instead.
- Vendor name (criterion 7): the failure names the path, never the word. Remove the reference; ask the owner if it
  is not clear what it is.
- Secret found (gitleaks): revoke the key first, then follow `docs/incidents.md`. Never rewrite history without the
  owner.
- Audit freshness (criterion 6): follow "Audit freshness alarm" in `docs/incidents.md`. Without write access you
  can't run the audit or add `fixes-audit`: ask the owner.
