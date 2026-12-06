# Implementation Readiness review: 07 CRM sync (design, PR diff, runbook, README, .env.example)

Mode: REVIEW. Scope: `/home/claude/gtm-stack/docs/designs/07-crm-sync.md`, the diff at `/tmp/claude-0/-home-claude/333919c8-9140-5f9e-95ea-60a50d35523c/scratchpad/pr2-src.diff`, `docs/runbook.md` sections 1, 2b, 3b and 4, the README section "Connect your CRM", and `.env.example`. I judged it as the RevOps operator who has to set it up, schedule it, map fields, monitor it and recover from failures using only these docs.

**Verdict:** The code path is close to ready. The operator docs are not. Salesforce setup and monitoring each have a gap that will strand a real operator. One design rule (mapping changes vs incremental runs) is missing, and its absence will quietly produce mixed data.

---

## External API facts: checked

| Claim | Verdict |
| --- | --- |
| HubSpot search: 200 per page | Right (`SEARCH_LIMIT = 200`). |
| HubSpot search: 10,000-result cap | Right. `_search` stops paging at `after = 9800` (`nxt + 200 <= 10000`) and restarts the window from the last modified time read. Cutting the time down to whole seconds in `_ms` only adds overlap (it can't skip records, since the filter is GTE). |
| `GTE` on `hs_lastmodifieddate` (contacts: `lastmodifieddate`) in epoch ms | Right. Passing the value as a string is accepted. |
| v4 batch association read `/crm/v4/associations/{obj}/companies/batch/read`, primary type 1 (contact to company) and 5 (deal to company) | Right. A 207 multi-status reply falls inside the client's 2xx success range, so a partial reply does not fail the page. See the Nit on blanked links. |
| HubSpot rate limits | **Wrong for this path.** The runbook says "about 10 calls a second". Search endpoints have their own, lower per-account limit (about 5 requests a second), and their replies don't include the usual rate-limit headers. An incremental contacts or deals page also costs 2 calls (search plus associations), not the "about one call per 200 changed records" in 2b. Backoff (6 attempts, up to 30 s) covers it in code. The docs understate the cost. |
| Salesforce client credentials: POST `<My Domain>/services/oauth2/token`, `grant_type=client_credentials`, Run As user | Right, and the My Domain-only rule is enforced by `instance()`. |
| `SystemModstamp >= <literal>` | Right field (indexed, and it catches system-driven changes). Unquoted `YYYY-MM-DDThh:mm:ssZ` is a valid SOQL datetime literal. |
| Salesforce setup UI: Connected App first, "newer orgs: External Client App" | **Out of date / backwards.** See finding 1. |

---

## Findings, ranked by severity

### Blocker

**1. Salesforce setup cannot be completed from the runbook in a current org.**
- **Scope:** runbook section 1, Salesforce step 2 (lines 32–40).
- **Problem:** Salesforce has moved new apps to External Client Apps (ECA). Creating new Connected Apps is off by default from Spring '26, and it is now Nov 2026. So the main path ("App Manager > New Connected App") usually is not available. The runbook gives ECA a parenthetical, but its follow-on steps are Connected App-only UI:
  - "Manage > Edit Policies"
  - "Manage Consumer Details"
- ECA puts these in different places:
  - **Setup > External Client App Manager > New External Client App**, Distribution State **Local**.
  - Under **API (Enable OAuth Settings)**: callback URL, scope `api`, and **Flow Enablement > Enable Client Credentials Flow**.
  - **Policies** tab > Edit > **OAuth Policies**: tick **Enable Client Credentials Flow** and set **Run As**.
  - **Settings** tab > **OAuth Settings** > **Consumer Key and Secret** (behind an email verification code).
- **Guidance:**
  - Write ECA as the main path, with numbered steps, and keep Connected App as the legacy path.
  - Add "changes can take up to 10 minutes to take effect". Otherwise the first try fails with `salesforce sign-in: the client id or secret was refused...`, and the operator chases the wrong cause.
  - Say which user licence and profile to use for the Run As user: the free **Salesforce Integration** user licence with the **Minimum Access – API Only Integrations** profile, plus the permission set. Without this, a startup may spend a paid seat or give the user a broad profile that breaks the "read-only" promise. That promise depends on the user's permissions, not just on the client.

### Major

**2. Changing the mapping file has no defined effect on data already in the warehouse.**
- **Scope:** design Goal 6 and "Modes"; runbook 3b.
- **Problem:** `choose_mode` ignores the mapping. After an operator adds `clay_industry` or a stage name, incremental runs re-map only records modified since the mark. The warehouse then holds rows from both mappings until the next daily full run (up to 24 h). Segments (`industry=` vs `vertical=`) and stage names will disagree across rows, and nothing tells the operator.
- **Guidance:** Pick one and document it:
  - (a) Store a hash of the mapping in `crm_sync_state` and force a full run when it changes (simplest, and automatic). Or
  - (b) Tell the operator in 3b: "after changing the mapping, run once with `SYNC_ARGS="--mode full"`".
- Also state that old `industry=<x>` segment rows are left behind, or that a full run removes them. Today `sweep` does not touch `segments`.

**3. Monitoring as documented cannot detect a dead scheduler, and its default does not measure the design's own primary metric.**
- **Scope:** runbook 2b lines 94–96; design Goal 4 and "Primary metric"; `cli/crm_sync.py` `_run` and `_status`.
- **Problems:**
  - `stale` is written only after a failed run. If cron stops, the machine is off, the token env file breaks before Python starts, or the mapping file fails to load, `status.json` is never rewritten. "Alert on `stale`" then never fires. Mapping errors return before `_status`, and lock refusals are raised outside `_run`.
  - The primary metric is "never older than the schedule plus one run" (about 2 h when hourly). The default `--max-age-hours 26` alerts after more than a day.
- **Guidance:**
  - Tell operators to alert on `now - at > N hours` and/or `status == "failed" && stale`.
  - Have `_status` always write `last_ok_at` and `stale`, on success too, so one rule works.
  - Write `status.json` on mapping errors and lock refusals.
  - Either set the default threshold from the schedule, or restate the metric.
  - Give one copy-paste monitor example, e.g. a cron line that runs `python3 -c` (or `jq`) on `status.json` and exits non-zero. "A monitor" is not actionable for a RevOps operator.

**4. launchd scheduling is described, not specified.**
- **Scope:** runbook 2b lines 87–89.
- **Problem:** No plist, no `security add-generic-password` step to put the key in Keychain, no `launchctl bootstrap` / `load` command, and no note that a LaunchAgent can read the login Keychain only while the user is logged in. A Mac operator cannot schedule from this text.
- **Guidance:** Add the full plist (`StartCalendarInterval` Minute 0, `WorkingDirectory`, a `ProgramArguments` wrapper that exports `HUBSPOT_TOKEN="$(security find-generic-password -s gtm-hubspot -w)"`, `StandardOutPath`/`StandardErrorPath`), plus the Keychain add command and the load command.

**5. `crm-import` and `crm-sync` share `out/crm/<crm>/warehouse.db`, and `crm-import` deletes it with no lock.**
- **Scope:** `cli/crm_import.py` lines 107–108 (`db.unlink`); runbook 2, 2b and "Your data on disk".
- **Problem:** A manual `crm-import` after scheduling:
  - wipes `crm_sync_state` and `crm_sync_runs`, so history is gone and the next sync is full;
  - removes any merges people approved, which the sync promises never to overwrite;
  - can unlink the database under a running sync.
- **Guidance:** Either make `crm-import` take the same `sync.lock` and refuse when sync state exists, or write to a separate folder. At minimum, tell operators in 2b: "once scheduled, don't run `crm-import` for that CRM".

**6. HubSpot mapping typos fail silently.**
- **Scope:** runbook 3b; `crm/mapping.py`; HubSpot pull.
- **Problem:** HubSpot simply leaves out unknown properties from replies. A misspelled `clay_employe_count` passes the name regex and gives nulls with no message. The only symptom is a completeness drop on the scorecard. Salesforce fails loudly (`INVALID_FIELD`), so the two CRMs behave differently, and the runbook doesn't say so.
- **Guidance:** Document it in 3b ("HubSpot ignores names it doesn't know: check the Internal name, then check completeness on the scorecard"). Or add a check that counts, per mapped property, how many records returned a value, and prints a fixed-template warning when the count is 0.

**7. No one tells the operator how to find HubSpot deal stage IDs.**
- **Scope:** runbook 3b `[hubspot.stages]`.
- **Problem:** Keys are internal stage IDs. For custom pipelines these are numeric strings, not `appointmentscheduled`.
- **Guidance:** Give the UI path (Settings > Objects > Deals > Pipelines > edit stage, internal ID). Note that numeric keys are valid bare TOML keys but are clearer quoted. For Salesforce, say keys are the StageName picklist **API name**.

**8. Live check never exercises the new API surface.**
- **Scope:** `.github/workflows/crm-live-check.yml` (runs `make crm-import` only); runbook 5.
- **Problem:** HubSpot search, v4 batch associations and window restart run only against mocks, along with the incremental SOQL path. None of these has been run against a real API, including whether service keys may call search and v4 associations.
- **Guidance:** Add a `crm-sync` step to the live check: one full run, then one incremental run against the test CRM. That turns the API-shape assumptions above into tested facts.

**9. Some association changes may not reach incremental runs.**
- **Scope:** design "HubSpot incremental"; Known limits.
- **Problem:** Incremental runs read only records whose `hs_lastmodifieddate` / `lastmodifieddate` moved. Whether re-pointing a deal's or contact's company association bumps those properties is not established in the design.
- **Guidance:** Confirm in the live check. If it doesn't, list "company re-associations show up at the next full run" under Known limits.

**10. "Constant memory" is overstated.**
- **Scope:** design Goal 2; runbook 2b ("does not need to fit in memory").
- **Problem:** `Import.ids` (every loaded id, needed for `sweep` and duplicate counting) and `Import.newest` grow with the CRM. Only row bodies are flushed every 5,000.
- **Guidance:** Say "memory grows with the number of records, not their size (roughly N × ~100 bytes)". Or move `seen` ids into a temp table.

### Nit

11. **Runbook section 1, HubSpot:** lines 8 and 10–11 contradict each other ("a super admin ... about 10 minutes" vs "a super admin, or a user with Developer tools access ... about 5 minutes"). Delete line 8.

12. **Makefile line 69:** the comment points to "docs/runbook.md, section 3". The sync section is 2b.

13. **Runbook section 4 is missing messages the code emits:**
    - `salesforce: no client id or secret given` (only one of the pair set)
    - `salesforce sign-in: HTTP <n>` and `salesforce sign-in: no access token in the reply`
    - `the sync start time is unreadable` (fix: `--mode full`)
    - `an object is hidden from this user`
    - `next-page link is not a query page`
    - `could not take the lock`
    - `unexpected <Type> while reading <crm>`

14. **Runbook 4, field-level security row:** it points the operator to "the fields listed in `salesforce.py`". Point to the list in section 1 plus the mapped fields instead.

15. **Python version under cron:** the cron line uses `PY=python3`. On a host where `python3` is 3.10, it fails on `datetime.UTC` / `tomllib` with a traceback, not a one-line message. Say "use the full path to a 3.11+ interpreter in cron". Also note that `out/crm-sync.log` grows without limit (logrotate or `newsyslog`).

16. **Lock:**
    - Two processes that both see a stale lock can race: one unlinks the other's fresh lock.
    - A hung run blocks the next 5 hourly runs, each exiting 1. Operators who alert on the exit code get noise.
    - `fcntl.flock` (see Zoom-out 2) removes both problems.

17. **`_link` and partial v4 errors:** a contact or deal whose v4 lookup came back in `errors` is upserted with `account_id = ""`, which blanks a previously good link until the next run. Leave the account link out of the update when the lookup did not return that id.

18. **Mapping fallback:** `pick` takes the first *non-empty* value, not the first *usable* one. A Clay text value such as `"51-200"` for `employees` wins over an empty standard field and then becomes null in `whole()`. Note it in 3b.

19. **`status.json` schema:** document the full schema in the runbook (`crm`, `status`, `at`, `mode`, `checks_met`, `checks`, `detail`, `last_ok_at`, `stale`), including which keys appear only on failure.

20. **Postgres claim:** the design says the upsert is "valid on SQLite and Postgres". The warehouse is SQLite-only (`sqlite3`, `CREATE TEMP TABLE` in `sweep`). Drop the claim or scope it.

21. **`.env.example`:** it doesn't say that when both client credentials and `SALESFORCE_ACCESS_TOKEN` are set, client credentials win. Add one comment line.

---

## Zoom-out (Skeptical Architect)

**Z1. Major — the incremental machinery may be YAGNI for the stated customer.**
- **Scope:** design Goals 1–3, "Modes", "HubSpot incremental".
- **Rationale:** The customer is a RevOps person at a fast-growing startup, so typically under 100k CRM records. By the runbook's own numbers a full HubSpot pull is about 1,000 calls (a few minutes), and Salesforce about 50 calls. An hourly *full* run is about 24k HubSpot calls a day, well inside daily limits. It would meet "freshness with fidelity" with deletes seen every hour, not every 24.
- **What it would remove:**
  - the search API and its separate rate limit
  - v4 association lookups
  - the 10,000-cap window restart and its "same moment" failure
  - per-object high-water marks and the 10-minute overlap
  - the 24-hour delete lag listed under Known limits
- **What it keeps:** streaming, upsert, sweep with the large-delete guard, the lock, run history and `status.json`.
- **Recommendation:** Ship full-every-run as the default. Add incremental behind `--mode incremental` (or later) when a customer's pull time demands it.

**Z2. Major — hand-rolled lock with a 6-hour stale heuristic.**
- **Scope:** design "One run at a time"; `sync.lock`.
- **Rationale:** `fcntl.flock` (stdlib, the same platforms cron and launchd run on) is released by the kernel when the process dies. That removes the stale-age guess, the takeover race, and the 6-hour blackout after a crash. Cron users could also wrap the command in `flock -n`.

**Z3. Nit — the 10,000-cap window restart is complexity for a rare case.**
- **Scope:** `_search`.
- **Rationale:** If incremental stays, a simpler rule is: when search reports `total > 10,000`, switch that object to the list (full) path for this run. That deletes the window-restart branch, the duplicate-at-boundary accounting and the "more than 10000 changed at the same moment" failure mode.

**Z4. Nit — four features in one PR.**
- **Scope:** the PR as a whole.
- **Rationale:** Scheduled sync, the Salesforce client-credentials sign-in, streaming and the field mapping are separable. The sign-in and streaming help `crm-import` on their own, and could land and be live-checked first. That would make the readiness gaps above (mapping vs incremental, monitoring) easier to review.

**Z5. Nit — overlapping monitoring surfaces.**
- **Scope:** run history, status file and scorecard.
- **Rationale:** `crm_sync_runs`, `status.json` and the `freshness:finished_at` scorecard check all report "when was the last good sync". Make `status.json` the single operator contract, with always-present `last_ok_at` and `stale`. Treat the others as internal history.
