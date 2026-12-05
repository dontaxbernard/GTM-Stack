# Design Critic review: 07-crm-sync.md (draft 1)

Mode: REVIEW. Scope: the whole spec, checked against `crm/{sync,mapping,hubspot,salesforce,__init__}.py`, `cli/crm_sync.py`, `data/warehouse.py`, `007_crm_sync.sql` and runbook sections 1, 2b, 3b and 4. I edited no files.

**Verdict:** the design does not yet meet its own primary metric (spec lines 16–18). A record changed in the CRM since the last good run is not reliably in the warehouse after the next run. There are at least four routine ways to lose an update until the next full run. One path permanently destroys merges a person approved. The runbook's cron setup produces no alert at all. Read-only enforcement, the query and mapping name checks, and the Salesforce sign-in are sound in outline.

---

## Blockers

### B1. The high-water mark after a full run is the newest record time read, not the run's start time, so updates made during the run are silently lost
- **Affected scope:** `sync.py:134-140` (`newest = imp.newest.get(obj) or ...`), `crm/__init__.py:377-381` (`saw`), spec Design "Modes" (l.47-49) and Goal 3.
- **Finding:** A full run reads with the list API in id order (HubSpot `/crm/v3/objects`, Salesforce SOQL with no ORDER BY), and `newest` is the largest last-modified time it saw.
  - Record A is read early and then edited at T1 while the run continues.
  - Record B is edited at T2 and read later in the same run.
  - If T2 − T1 > 10 minutes, the next incremental run starts at T2 − 10 min and never re-reads A.
  - A's change is missing until the next full run, up to 24 hours later.

  A full pull of a large CRM at a fast-growing startup easily lasts more than 10 minutes while reps are editing, so this happens every day, silently. Nothing counts it.
- **Recommendation:** for a full run, set the mark to `min(newest, run start in CRM time) − overlap`. Better, record the CRM's server time at the start of the run: the `Date` header, or Salesforce `SELECT SystemModstamp ... ORDER BY SystemModstamp DESC LIMIT 1`. The spec should state the invariant: "the mark is never later than the earliest moment at which an unread change could have been made."

### B2. The full-run sweep permanently destroys merges a person approved, and touches rows that are not this CRM's
- **Affected scope:** `sync.py:101-103` (`UPDATE accounts SET merged_into = NULL WHERE merged_into IN (SELECT id FROM crm_gone)`), spec "Deletes" (l.63-65: "Another CRM's rows are never touched"), Goal 2 ("a merge a person approved is never overwritten").
- **Finding:**
  - **(a) Other CRMs' rows.** The UPDATE has no CRM-prefix filter. Any account of another CRM, or a non-CRM account (enrichment, engine), whose `merged_into` points at a removed account has its merge cleared. This contradicts l.65 directly.
  - **(b) Approved merges are not recoverable.** Removal is driven by "the pull did not return it". That includes temporary causes:
    - a Salesforce sharing or permission change that hides less than 50%;
    - a mapping change that turns contacts into `no_email` skips;
    - a HubSpot record that briefly fails to list.

    When the account comes back, `upsert` inserts it with `merged_into = None`. The `keep` rule protects only updates, not inserts. Losing merges that point at the account also cannot be undone. The run does not report how many merges it cleared.
- **Recommendation:**
  - Scope the UPDATE to `substr(account_id,1,len(prefix)) = prefix`, or refuse to sweep an account that any non-prefix row points at.
  - Soft-delete instead of `DELETE`: add a `deleted_at`/`removed_in_run` column, and hard-delete only after N consecutive full runs agree.
  - Count cleared merges in `crm_sync_runs` and fail the delete guard when any approved merge would be cleared.

---

## Major

### M1. HubSpot incremental search pages by offset over a sort key that changes while it reads, so records are skipped
- **Affected scope:** `hubspot.py:91-110` (`after` is an offset; `sorts` ascending on `hs_lastmodifieddate`), spec "HubSpot incremental" (l.51-58).
- **Finding:** Search paging is offset-based (`after` = "200", "400", ...). When a record already read is modified mid-run, it moves to the end of the result set. Every unread record shifts left by one, so the next page skips one record. That record's modified time is below the run's final `newest`, so the next window never covers it.

  The same thing happens at the 10,000-result window restart. Hourly runs at a busy CRM, workflows and Clay enrichment writing back constantly, make this routine. The miss is bounded only by the next full run (24h).
- **Recommendation:**
  - Use keyset paging rather than offsets: each page is `GTE last_seen_ms` with id as a tie-break filter, or always restart the window from the last modified time read.
  - Or cap the window's upper bound (`LT run_start_ms`) so records edited mid-run fall into the next run, and set the mark to that upper bound minus overlap.
  - Document the paging semantics in the spec.

### M2. The duplicate check keeps the first, older copy of a record, yet the mark still advances past the newer copy
- **Affected scope:** `crm/__init__.py:548-554` (`_first`), `hubspot.py:159` and `salesforce.py:310` (`imp.saw` runs before `add_*`), spec l.53-54 and Known limits l.86.
- **Finding:** On a window restart, or when a record is modified and re-sorted mid-run, the second copy is the newer one. `_first` drops it as `duplicate_id`, but `saw()` has already moved `newest` to its timestamp. The warehouse keeps the stale version and the next run starts after the newer one. Spec l.86 ("counted, never doubled") hides the fact that the newer copy is the one discarded.
- **Recommendation:** upsert is already idempotent, so write every copy and keep the newest by modified time. Use the id set only for counting. Alternatively, call `saw()` only for records that are actually written.

### M3. "Constant memory" (Goal 2, runbook 2b) is false
- **Affected scope:**
  - `crm/__init__.py:362`: `ids` holds every loaded id for the whole run, which a full run needs for `sweep`.
  - `sync.py:87-91`: `seen` and `have` are built in memory.
  - `cli/crm_sync.py:76`: `warehouse.rows()` loads every row of every table into Python for the data-quality suite on every hourly run.
- **Finding:** Memory grows with the size of the CRM (millions of tuples), and worse with the size of the warehouse, every hour. The runbook tells operators "a large CRM does not need to fit in memory".
- **Recommendation:**
  - Put seen ids in a TEMP table (insert them in the sink) and sweep with an anti-join.
  - Compute the data-quality checks in SQL, or only on full runs.
  - Restate Goal 2 as "memory bounded by flush size plus the id set" if you keep the current design.

### M4. A mapping typo or a property the token can't read silently overwrites good warehouse data with nulls
- **Affected scope:** `mapping.py:255-261`, `mapping.py:268-287`, `warehouse.py:208` (upsert overwrites every non-`keep` column), spec "Mapping names are checked" (l.72-74), runbook 3b.
- **Finding:** Names are checked for shape only, never for existence.
  - **HubSpot:** a property that doesn't exist, or that the token can't read, is silently returned as absent. `industry = ["industy"]` turns every re-read account's industry and segment into NULL, then the full run rewrites all accounts.
  - **Salesforce, case:** API names are case-insensitive in SOQL, but `pick()` looks keys up case-sensitively. The REST reply uses the field's canonical casing (to be verified against a live org). `loss_reason = ["loss_reason__c"]` therefore reads None every time.
  - **Salesforce, duplicates:** the dedupe against `FIXED` is case-sensitive, so a field listed in two casings causes a "duplicate field selected" SOQL error.
  - **Misleading error:** a nonexistent Salesforce field is reported as "hidden … (field-level security)" (runbook l.169).
- **Recommendation:**
  - At startup, validate every mapped name against the CRM's schema with a declared GET read: HubSpot `/crm/v3/properties/{obj}`, Salesforce `/sobjects/{obj}/describe`. Fail with the key name.
  - Normalise Salesforce names to their canonical casing from the describe call.
  - Add this to the spec as the mapping-safety guarantee. "Can never change what a query does" is not the same as "can't destroy data".

### M5. Changing the mapping file has no defined effect on existing rows
- **Affected scope:** spec Goal 6, `sync.py:56-62` (`choose_mode` ignores the mapping), the state table.
- **Finding:** After a mapping edit, incremental runs apply the new fields, stages and segments only to records that later change. The warehouse holds two meanings for up to 24 hours. Segment ids also change (`industry=x` becomes `vertical=y`), and the old segment rows are never removed.
- **Recommendation:** store a hash of the mapping in `crm_sync_state` or `crm_sync_runs` and force a full run when it changes. Define cleanup of orphaned segments.

### M6. The delete guard is too loose to catch a partial loss of access, and a refusal turns every hourly run into a failing full pull
- **Affected scope:** `sync.py:32-33, 92-95`, `sync.py:56-62`, spec "Deletes" (l.63-67).
- **Finding:**
  - **(a) Threshold.** The guard fires only above 50% of a table. A Salesforce integration user that loses visibility of a business unit or record type (say 40% of accounts) silently deletes them, and with them their human merges (see B2).
  - **(b) Repeat behaviour.** After a `SyncRefused`, there is still no successful full run, so `auto` chooses `full` every hour. Each hour is a complete CRM pull that is refused again. Incremental runs stop. API quota burns 24 times a day until a person acts.
  - **(c) Claim.** The guard stops "before changing anything" only for deletes. Every row has already been upserted.
- **Recommendation:**
  - Lower the threshold: for example, more than 5% or more than N rows relative to the previous full run's count stored in `crm_sync_runs`.
  - After a refused full run, fall back to incremental mode until a person acknowledges, or back off the full run.
  - Correct the spec wording.

### M7. The setup the runbook describes has no alerting path; spec and runbook assume the scheduler "alerts" on exit 1
- **Affected scope:** spec l.69, runbook l.84 and l.94-96, `cli/crm_sync.py:101` and `:120`.
- **Finding:**
  - cron does not alert on a non-zero exit, and the documented cron line redirects all output to a log file, so even MAILTO receives nothing.
  - `status.json` sets `stale` only after a failed run. If the run never happens (crontab removed, host down, process killed by OOM or a reboot mid-run), `status.json` keeps saying `"status": "ok"` indefinitely. The runbook tells monitors to alert on `stale`, so nothing fires.
  - A killed run also leaves a `running` row in `crm_sync_runs` and a lock that blocks runs for 6 hours.
  - Lock refusals and mapping errors exit before `status.json` is written.
- **Recommendation:**
  - Always write `last_ok_at` and `stale` on success too, and tell monitors to alert on `now − last_ok_at`, not on a field the run itself writes.
  - Write `status.json` on every exit path.
  - Mark leftover `running` rows `failed` on the next start.
  - Give a cron example that actually alerts (a dead-man's-switch or healthcheck ping).

### M8. The stale-lock takeover allows two runs at once, and the first run's cleanup deletes the second run's lock
- **Affected scope:** `sync.py:157-181`, spec "One run at a time" (l.69-70).
- **Finding:**
  - The lock's mtime is never refreshed, so a live full run longer than 6 hours is "taken over". That is plausible for a multi-million-record CRM, or under sustained 429 backoff.
  - The original holder's `finally: path.unlink()` then deletes the new holder's lock. A third run can then start.
  - Two runs over one SQLite file can interleave sweeps, upserts and mark updates.
- **Recommendation:**
  - Touch the lock on each flush, and treat a lock as stale by heartbeat age rather than creation age. Alternatively, use `fcntl.flock`, which the kernel releases when the process dies, so no takeover is needed.
  - Unlink only if the file still holds this run's pid and nonce.

### M9. Association changes on HubSpot deals are probably invisible to incremental runs
- **Affected scope:** `hubspot.py:115-132`, spec "HubSpot incremental" (l.55-58).
- **Finding:** The design assumes that re-linking a deal to a different company bumps the deal's `hs_lastmodifieddate`. HubSpot does not document this, and association-only changes generally do not update it. Re-parented deals, which affect account-level pipeline, stay wrong until the next full run.

  Contacts are partly covered by `associatedcompanyid`, but a contact whose only change is a non-primary association is not.
- **Recommendation:** verify against a live portal and state the result in Known limits. If the assumption fails, re-resolve associations for open deals on each run, or accept and document 24-hour lag for re-parenting.

### M10. Deletes rely entirely on the daily full pull, the most expensive and failure-prone path, although cheap incremental delete reads exist
- **Affected scope:** spec "Deletes" and Known limits (l.84-85).
- **Finding:** Deletes are visible only when a full run succeeds. Given M6(b), a single refusal stops delete propagation indefinitely.
  - HubSpot: `GET /crm/v3/objects/{obj}?archived=true` lists archived records with `archivedAt`.
  - Salesforce: `GET /sobjects/{obj}/deleted/?start=&end=` (30-day window). Merges show up there as deletes.

  Both are GET reads that fit the read-only policy.
- **Recommendation:** add incremental delete reads, and keep the full sweep as a less frequent reconciliation (for example weekly).

---

## Nits

- **N1. Unbacked overlap figure.** The spec says the index lags "a few moments" (l.49); the 10-minute overlap is not justified. It should be configurable, and the stated rationale should cover long Salesforce transactions whose SystemModstamp is earlier than their commit.
- **N2. Salesforce query cursor after re-sign-in** (`salesforce.py:297-303`). After re-sign-in mid-query, the code resumes the `nextRecordsUrl` cursor with a new session. Confirm a cursor survives a new session for the same user, or restart the object's query on re-auth. Cursors also expire after about 15 minutes idle, which matters if a sink flush is slow.
- **N3. `HOSTS` accepts any `*.force.com` host** (`salesforce.py:204`), including public Salesforce Sites hosts owned by other orgs. The client secret goes wherever the instance URL points. Restrict to `*.my.salesforce.com` and `*.sandbox.my.salesforce.com`.
- **N4. HubSpot search rate limits are not stated.** Search has its own per-account rate limit (about 5 requests per second), separate from the general limit the runbook quotes, plus one v4 associations call per page. State the expected calls and seconds per 10,000 changed records. Confirm the 6-attempt, 30-second-max backoff survives sustained search 429s without failing the run.
- **N5. A 10,000-in-one-moment failure isn't self-healing.** In `auto`, this failure (`hubspot.py:107-109`) repeats every hour until the 24-hour full run is due. Fall back to a full run for that object automatically.
- **N6. Segment rows overwrite engine segments.** Segment rows are upserted with `version=1` and fixed rules (`crm/__init__.py:536`). If the warehouse also holds an engine segment with the same `vertical=` id, it is overwritten on every run.
- **N7. Unhelpful mark when an object has no records.** A full run with no records of an object sets its mark from the local clock (`sync.py:136`), not CRM time. This is harmless only because of the overlap; say so.
- **N8. Skips can cause deletes.** Records that become skipped (`no_email`, `no_created_at`) are removed by the sweep because they are not in `ids`. That may be intended, but the spec should say so, because a mapping change can turn it into mass deletion (see M4 and M6).
- **N9. Runbook duplication.** Runbook section 1 has two conflicting HubSpot intro lines ("about 10 minutes" and "about 5 minutes", l.8-11).
- **N10. Spec gaps:**
  - No expected run time or memory for a target CRM size (for example 1M contacts and 200k deals).
  - No statement of what happens to the SQLite file under concurrent readers, such as the next PR's builds 2–5.
  - No retention policy for `crm_sync_runs`, which grows by about 8,760 rows a year per CRM.

## Priority order
Fix B1, B2, M1, M2 and M4 before this runs against a customer CRM; these are correctness and data-loss problems. M6, M7 and M8 are operability gates for unattended hourly use. Address M3 before claiming support for large CRMs.
