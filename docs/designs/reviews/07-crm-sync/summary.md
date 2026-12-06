# EGM review of CRM sync: what changed

Three fresh reviewers (design critic, structural, implementation readiness with zoom-out) read draft 1, the code
and the runbook; reports in this folder. Changes in draft 2:

- **No missed edits during long runs.** A full run's mark is its start time, and an incremental run's mark is
  capped at its start, so a record edited while a run reads is read by the next one.
- **HubSpot search pages by time, not offset.** Each page starts again from the last modified time read, in
  milliseconds, so a record edited mid-run can't shift the rest and make one be skipped. Offset paging is left
  only for a page that shares one millisecond.
- **Delete guard.** It compares with what a table held before the run (a token pointed at another portal of the
  same size is now refused) and stops above a tenth of a table (and, after the council, above 500 rows). After
  a refused full run, `auto` runs incremental for 6 hours before trying full again, instead of a whole-CRM pull
  every hour.
- **Lock.** `fcntl.flock`, released by the kernel when a run exits or dies: no stale-lock guess, no takeover
  race. `crm-import` takes it too and refuses to replace a warehouse that has sync history. A run left
  `running` by a killed process is closed at the next start; an interrupt is recorded as failed.
- **Monitoring.** Every run writes `status.json` with `last_ok_at` and `stale` (default 3 hours), including
  mapping errors; a run refused by the lock leaves it to the run that holds it. The freshness check left the
  scorecard, since a run that just succeeded is always fresh. The runbook gives a monitor check.
- **Mapping.** A changed mapping makes the next run full. Salesforce names match without regard to case and
  never repeat a fixed field. Mapped properties that gave no value in any record are printed and listed in
  `status.json` (HubSpot drops unknown names silently). Columns other builds fill (`merged_into`,
  `first_touch_id`, `seniority`) are never overwritten by a re-read.
- **Salesforce.** Instance URLs must be My Domain hosts. The runbook leads with External Client Apps, the free
  Integration user licence and the 10-minute wait after setup.
- **Docs.** launchd plist, cron with a full Python path, the `status.json` schema, every failure message, how
  to find stage ids, and the live check now also runs a full and an incremental sync.

Left as named limits (spec 07): deletes wait for the daily full run (no archived or `getDeleted` reads);
association-only changes on HubSpot until the live check settles them; a removed-then-returned account loses its
merge; partial association failures; first-non-empty mapping values; no schema check of mapped names (needs more
scopes). Kept incremental reads rather than an hourly full pull (zoom-out Z1): a large CRM's full pull doesn't fit
an hourly schedule, and the full run still reconciles daily.

## Council (5 advisors, anonymous peer review, chairman) on draft 2

The chairman's verdict: keep one PR (splitting out Salesforce costs a git beginner more than it saves), fix four
things, and prove incremental sync live before merging. Changes in draft 3:

- **Soft deletes.** A full run marks rows `deleted_in_crm_at` instead of removing them, so nothing is
  irreversible and a record that comes back keeps its merge (that known limit is gone). The guard also caps
  marks at 500 rows, and `status.json` sets `deletes_stale` when full runs keep failing while incremental runs
  stay green.
- **Id tie-breaker.** HubSpot search never uses its own offset cursor: a page that ends inside one millisecond
  goes on by `hs_object_id`, so a Clay bulk write of any size is read in full and the 10,000-result cap no longer
  applies.
- **Clock check.** The CRM's `Date` header is compared with this computer's clock; more than 5 minutes apart
  stops the run before any mark moves.
- **Recovery and readers.** Each full run copies the warehouse to `warehouse.db.bak` first (restore is one `cp`);
  WAL mode lets the other builds read during a sync.
- **Live proof.** A full run, edits in HubSpot (including a Clay-style write and a deleted contact), then two
  incremental runs on the owner's real portal, before merge.

Parked: change history for stage and amount (a good PR 4); schema checks of mapped names (needs more scopes).
