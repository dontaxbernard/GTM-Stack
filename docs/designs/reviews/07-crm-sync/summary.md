# EGM review of CRM sync: what changed

Three fresh reviewers (design critic, structural, implementation readiness with zoom-out) read draft 1, the code
and the runbook; reports in this folder. Changes in draft 2:

- **No missed edits during long runs.** A full run's mark is its start time, and an incremental run's mark is
  capped at its start, so a record edited while a run reads is read by the next one.
- **HubSpot search pages by time, not offset.** Each page starts again from the last modified time read, in
  milliseconds, so a record edited mid-run can't shift the rest and make one be skipped. Offset paging is left
  only for a page that shares one millisecond.
- **Delete guard.** It compares with what a table held before the run (a token pointed at another portal of the
  same size is now refused), stops above a tenth of a table and more than 5 rows, and counts and prints approved
  merges a removal clears. After a refused full run, `auto` runs incremental for 6 hours before trying full
  again, instead of a whole-CRM pull every hour.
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
