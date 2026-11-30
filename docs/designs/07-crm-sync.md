# CRM sync: scheduled, incremental, mapped, read-only

Status: draft 1. Builds on [06 CRM connectors](06-crm-connectors.md).

## Problem

`crm-import` reads the whole CRM and rebuilds the warehouse each time. A company running GTM Stack needs the
warehouse kept current on a schedule without re-reading everything, a Salesforce connection that doesn't expire
after a few hours, large CRMs that don't have to fit in memory, and its own fields: custom properties, the
fields Clay fills in the CRM, its deal stage names and its segments.

**Internal customer:** RevOps, who schedules it once and reads the scorecard and status file.

## Primary metric

**Freshness with fidelity:** the warehouse is never older than the schedule plus one run, every record a run
reads ends in exactly one counted outcome, and a record changed in the CRM since the last good run is in the
warehouse after the next one.

## Goals

1. `make crm-sync CRM=hubspot|salesforce` for a scheduler (cron, launchd, a private CI). The first run is full;
   later runs read only records modified since the last good run; a full run every `--full-every-hours` (24)
   removes records the CRM no longer has.
2. Rows are upserted as they arrive (every 5,000 rows), so a CRM of any size streams through constant memory, a
   re-read record is updated, never doubled, and a merge a person approved (`merged_into`) is never overwritten.
3. The high-water mark moves only when the whole run succeeds, so a failed run is repeated by the next one.
4. Every run is recorded in `crm_sync_runs` (mode, times, status, loaded, skipped, removed, a fixed failure
   message). `status.json` gives a monitor the last outcome; after a failure it also gives the last good sync's
   time and whether that is older than `--max-age-hours` (26).
5. Salesforce signs in with the OAuth client-credentials flow (`SALESFORCE_CLIENT_ID`,
   `SALESFORCE_CLIENT_SECRET`) and signs in again when the token expires mid-run, at most 3 times a run. A ready
   `SALESFORCE_ACCESS_TOKEN` still works.
6. An optional TOML mapping file (`--mapping`) names, per CRM, which properties fill each warehouse field (a
   fallback chain, the first non-empty one wins, so a Clay-filled property can back up the standard one), open
   deal stage names, and industry-to-segment rules (`vertical=<name>`, which joins the engine's segments).
7. Still read-only by construction: the only new calls are reads, each declared, and the POST ones (HubSpot
   search and association reads, the Salesforce sign-in) are named one by one as reads the API takes as POST.

## Non-goals

Writes to the CRM. Running the scheduler itself (the company's cron or CI does that). Pointing builds 2 to 5 at
the synced warehouse (next PR). More CRMs. A web UI for the mapping file.

## Design

**Modes.** `auto` runs full when there is no sync state for every object, no successful full run, or the last
one is older than `full_every`; otherwise incremental. Incremental asks for records modified at or after the
saved mark minus a 10-minute overlap, because HubSpot's search index lags a few moments behind writes.

**HubSpot incremental.** `POST /crm/v3/objects/{obj}/search`, `GTE` on `hs_lastmodifieddate` (contacts:
`lastmodifieddate`), sorted ascending, 200 a page. Search stops at 10,000 results per query, so before the
cursor would pass that, the next window starts at the last modified time read (GTE, so records at that instant
are read twice and the repeat is counted as `duplicate_id`). If more than 10,000 records share one instant the
window can't move and the run fails with a message saying to run a full sync. Search returns no associations,
so each page's companies come from one v4 batch read (`/crm/v4/associations/{obj}/companies/batch/read`): the
primary company (association type 1 for contacts, 5 for deals), else the lowest id. A contact whose own
`associatedcompanyid` is set needs no lookup.

**Salesforce incremental.** The same query with `WHERE SystemModstamp >= <time>`. The time is text this code
wrote and is checked again against the timestamp format before it joins the query.

**Deletes.** Only a full run removes rows: those of this CRM (`hubspot:` / `salesforce:` ids) the pull did not
return, deals and contacts first, then accounts after clearing merges that pointed at them. Another CRM's rows
are never touched. If a full run would remove more than half of a table and more than 5 rows, it stops before
changing anything (`SyncRefused`): a token that suddenly sees less must not empty the warehouse.
`--allow-large-delete` is the reviewed override.

**One run at a time.** A lock file (`O_EXCL`) per CRM; a second run is refused and exits 1, so the scheduler's
own alert fires. A lock older than 6 hours is from a run that died and is taken over.

**Mapping names are checked.** Property names must match each CRM's naming rules (HubSpot lower-case internal
names, Salesforce API names), at most 5 per field, so a mapping file can change which fields are read, never
what a query does. Segment names are lower-case slugs.

**Tables.** Migration `007_crm_sync.sql` adds `crm_sync_state (crm, object, since)` and `crm_sync_runs`.
`warehouse.upsert` uses `INSERT ... ON CONFLICT (key) DO UPDATE`, valid on SQLite and Postgres.

**Logs.** As before, every printed line and `status.json` is a fixed template plus numbers; a failure names the
error's type, never its text, when the error is unexpected.

## Known limits

- Records deleted in the CRM stay in the warehouse until the next full run (24 hours by default). HubSpot
  search does not return archived records, and Salesforce's deleted-records API is not read.
- Records modified during a run may be read again next run (the overlap); this is counted, never doubled.
- Salesforce fields hidden by field-level security still fail the query with a named error.
- Amounts stay in each deal's own currency.
- The scheduler, its alerting, and where `out/` lives are the company's choice; the runbook shows cron and
  launchd.
