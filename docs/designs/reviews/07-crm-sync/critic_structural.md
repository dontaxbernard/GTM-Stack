# Structural Goldfish review: CRM sync (spec 07-crm-sync.md vs. PR2 source)

Mode: REVIEW, applied to code against the spec. All 122 tests in `tests/crm` pass. I checked findings 2 and 6 with a scratch script that touched no repo files; the rest come from reading the code. Findings are ranked by severity.

---

## Blocker

**1. The full-run high-water mark is the newest modified time seen, but the HubSpot list pull is not a snapshot, so changes made during the run are lost**
- **Severity:** Blocker
- **Affected Scope:** `src/gtm_stack/crm/sync.py:134-140`, `src/gtm_stack/crm/__init__.py:70-74`, `src/gtm_stack/crm/hubspot.py:64-79`
- **Description & Rationale:** After a full run, `crm_sync_state.since` is set to `imp.newest[obj]`, the largest `hs_lastmodifieddate` read. The v3 list API pages live data in id order, not by modified time.
- **Failure scenario:** A full contacts pull takes 40 minutes. At t0+5m, page 1 is read and holds contact A. At t0+20m, a rep edits A. At t0+35m, page 300 is read and holds contact B, last edited at t0+34m. The mark becomes t0+34m. The next incremental run starts at t0+24m (mark minus the 10-minute overlap), so A's edit at t0+20m is never read. It reaches the warehouse only at the next full run, up to 24 hours later.
- **Spec impact:** This breaks the primary metric ("a record changed in the CRM since the last good run is in the warehouse after the next one").
- **Fix direction:** For full runs, use min(run start, newest), minus a margin.
- Salesforce is not affected, because its query cursor is a snapshot.

## Major

**2. The large-delete guard counts after the upserts, so replacing the data wholesale is never refused**
- **Severity:** Major
- **Affected Scope:** `src/gtm_stack/crm/sync.py:85-95`, `sync.py:122-124`
- **Description & Rationale:** `have` is counted after the new rows are already upserted, and ids carry no portal or org id (only the `hubspot:` / `salesforce:` prefix).
- **Failure scenario (verified with a scratch script):** `HUBSPOT_TOKEN` is pointed at a sandbox or another portal of similar size. There are 100 old accounts and 100 new ones. `gone` is 100 and `have` is 200. 100 > 0.5 × 200 is false, so the sweep deletes all 100 real accounts and their approved merges with no `SyncRefused`.
- **Spec drift:** The spec says the guard "stops before changing anything", but the upserts have already been committed by the time `sweep` runs.
- **Fix direction:** Compute the share against the row count from before the run, and consider storing the portal or org id in the sync state and checking it.

**3. Incremental HubSpot search pages by offset over a live sorted result, so a record edited mid-run can make the window skip another record**
- **Severity:** Major
- **Affected Scope:** `src/gtm_stack/crm/hubspot.py:91-110`
- **Description & Rationale:** Search's `after` is a numeric offset into a result set sorted ascending by `lastmodifieddate`.
- **Failure scenario:** A record already read on page 1 is edited during the run, so it moves to the end of the order. Every later record shifts down one position. The record that was at offset 200 is now at 199, which is on a page already read, and page 2 starts at the new offset 200. That record's modified time is below the final mark. If it is more than 10 minutes older than the mark (any run longer than the overlap), it is missed until the next full run.
- **Same mechanism at window restarts:** The restart at `last` uses second-truncated times (`_ms`, lines 56-61), which re-reads some records but does not prevent this skip.
- **Tests:** No test changes data between pages.

**4. `crm-import` deletes the database that `crm-sync` keeps between runs, and takes no lock**
- **Severity:** Major
- **Affected Scope:** `src/gtm_stack/cli/crm_import.py:96-110`, `src/gtm_stack/cli/crm_sync.py:53,69`
- **Description & Rationale:** Both commands use `out/crm/<crm>/warehouse.db`, and `crm-import` calls `db.unlink()`. Two failures follow:
  - Running `make crm-import` while a scheduled sync is running unlinks the file under the open connection. The sync then commits into an orphaned inode and its results vanish.
  - Running it between syncs wipes every approved `merged_into` merge, the `crm_sync_runs` history and the sync state. The next `status.json` then reports stale or first-run.
- **Structure:** The lock exists only in `crm_sync`, so the "one run at a time" invariant is not enforced at the shared resource.

**5. Lock takeover is unsafe: no heartbeat, and a race between two takeovers**
- **Severity:** Major
- **Affected Scope:** `src/gtm_stack/crm/sync.py:157-181`
- **Description & Rationale:**
  - **(a) No heartbeat.** The lock's mtime is set only when it is created. A legitimately long full run (a large HubSpot portal at 100 records a page, throttled by the 10-second rolling limit with backoff up to 30 s) passes 6 hours. The next hourly run takes the lock over and both runs write and sweep at once. When the first run finishes, its `finally` unlinks the second run's lock, so a third run can start too.
  - **(b) Takeover race.** Two runs both see a stale lock. A unlinks it and creates a new one. B, still in its stale branch, unlinks A's fresh lock (line 173) and creates its own. Both now run.
  - **(c) Dead lock on SIGKILL.** A run killed by SIGKILL or a CI timeout leaves the lock. Every hourly run for up to 6 hours then exits 1 without updating `status.json` (`crm_sync.py:80-82`). A monitor reading `status.json` still sees the last `ok`, contrary to Goal 4.

**6. Salesforce mapping names that differ only in case pass validation but read nothing**
- **Severity:** Major
- **Affected Scope:** `src/gtm_stack/crm/mapping.py:50`, `mapping.py:74-80`, `src/gtm_stack/crm/salesforce.py:135-149`
- **Description & Rationale:** The name regex accepts any case, and the code comments say Salesforce names are case-insensitive. SOQL does accept `loss_reason__c`, but the JSON reply keys use the canonical case (`Loss_Reason__c`), and `pick` does an exact `dict.get`.
- **Failure scenario (verified with a scratch script):** `loss_reason = ["loss_reason__c"]` gives `pick(...) == None` on every record. The field silently loads empty, which defeats the Clay-fallback purpose of Goal 6, and no error or count reports it.
- **Second effect:** A mapped name that equals a FIXED field in another case (for example `id` or `accountid`) produces a duplicate-field SOQL error.
- **Fix direction:** Compare case-insensitively in `pick` for Salesforce.

**7. Upsert overwrites every column except `merged_into`, wiping values set outside the CRM**
- **Severity:** Major
- **Affected Scope:** `src/gtm_stack/crm/sync.py:73-75`, `src/gtm_stack/crm/__init__.py:258-263, 277-278, 294-299`
- **Description & Rationale:** Every re-read rewrites these columns with CRM-only values:
  - `opportunities.first_touch_id` is set to `None`.
  - `contacts.seniority` is set to `None`.
  - `accounts.source_ids` is set to `{"crm": ...}`.
- **Failure scenario:** The spec names the next PR as pointing builds 2 to 5 at this warehouse. Any attribution or enrichment they write into these columns is erased on the next hourly run that re-reads the record.
- **Structure:** The keep-list is hard-coded inside `writer()` and keyed by table name, instead of being declared beside the schema or row builders that own those columns.

## Nit

**8. BaseException leaves a run marked `running` forever**
- **Severity:** Nit
- **Affected Scope:** `src/gtm_stack/crm/sync.py:120-130`
- **Description & Rationale:** `KeyboardInterrupt` or `SystemExit` (for example a scheduler's SIGTERM handler) skips `_finish`. The `crm_sync_runs` row stays `status='running'` with no `finished_at`.

**9. Explicit `--mode incremental` with no saved state runs as full without a sweep**
- **Severity:** Nit
- **Affected Scope:** `src/gtm_stack/crm/sync.py:118-119`, `hubspot.py:154-156`
- **Description & Rationale:** With no state, `since` is `{}`, so every object is read whole through the list API, but the run is recorded as `incremental` and nothing is swept. It also inherits the mark problem in finding 1.
- **Spec:** "The first run is full" holds only for `auto`.

**10. Search times are truncated to whole seconds**
- **Severity:** Nit
- **Affected Scope:** `src/gtm_stack/crm/hubspot.py:56-61, 106-109`
- **Description & Rationale:** HubSpot times carry milliseconds, but `_ms` drops them. The "more than 10,000 at the same moment" refusal therefore fires for a bulk import spread over one second, not one instant. Auto mode recovers within `full_every` (24 h), so this is a noise and availability issue.

**11. MigrationError is not caught by the CLI**
- **Severity:** Nit
- **Affected Scope:** `src/gtm_stack/cli/crm_sync.py:70-73`
- **Description & Rationale:** `warehouse.migrate` runs outside `_run`. A `MigrationError` prints a traceback and writes no `status.json`, which bypasses the "fixed template" logging rule.

**12. The sign-in limit counts renewals only**
- **Severity:** Nit
- **Affected Scope:** `src/gtm_stack/crm/salesforce.py:122-130`, `cli/crm_import.py:78-79`
- **Description & Rationale:** `MAX_SIGN_INS` does not count the first sign-in, so a run can sign in 4 times. The spec says "at most 3 times a run".

**13. Duplicated constants and a CLI module used as a library**
- **Severity:** Nit
- **Affected Scope:** `sync.py:27-28`, `cli/crm_import.py:43`, `cli/crm_sync.py:36`
- **Description & Rationale:**
  - `OBJECTS` is defined three times, and `hubspot.OBJECTS` means something different.
  - `crm_sync` uses `cli/crm_import` for connector wiring (`pull`, `suite`, `counts_table`). The layer rules allow it, but wiring credentials to connectors lives in a command module.
  - `sync.run` takes both `now` and `clock`; one is redundant.

## Untested edges

These are the gaps behind the findings above:
- Records changing between pages, for both the full list pull and incremental search (findings 1 and 3).
- A sweep where the new rows roughly equal the old ones (finding 2).
- `crm-import` running against an existing synced database (finding 4).
- A lock held longer than 6 hours, and the two-process takeover race (finding 5).
- Lower-case Salesforce custom-field mappings (finding 6).
- Re-reads preserving columns not sourced from the CRM (finding 7).
- v4 association replies that are themselves paged (more than 500 associations on one record).
- A deal whose company association changes without a change to `hs_lastmodifieddate`.

The layer rules hold: `crm/sync.py` imports only `crm` and `data`, and the CLI sits on top.
