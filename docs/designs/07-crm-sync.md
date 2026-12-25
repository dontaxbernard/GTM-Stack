# CRM sync: scheduled, incremental, mapped, read-only

Status: draft 3 (after design review and council; [what changed](reviews/07-crm-sync/summary.md)). Builds on [06 CRM connectors](06-crm-connectors.md).

## Problem

`crm-import` reads the whole CRM and rebuilds the warehouse each time. A company running GTM Stack needs the
warehouse kept current on a schedule without re-reading everything, a Salesforce connection that doesn't expire
after a few hours, large CRMs that stream instead of loading at once, and its own fields: custom properties, the
fields Clay fills in the CRM, its deal stage names and its segments.

**Internal customer:** RevOps, who schedules it once and watches `status.json`.

## Primary metric

**Freshness with fidelity:** every record a run reads ends in exactly one counted outcome, and a record changed
in the CRM before a run starts is in the warehouse when that run succeeds. With an hourly schedule the warehouse
is at most about two hours behind, and `status.json` says `stale` when it isn't.

## Goals

1. `make crm-sync CRM=hubspot|salesforce` for a scheduler (cron, launchd, a private CI). The first run is full;
   later runs read only records modified since the last good run; a full run every `--full-every-hours` (24)
   marks records the CRM no longer has (`deleted_in_crm_at`). Nothing is ever removed, so a record that comes back
   is unmarked with its merges, attribution and enrichment intact. Readers of CRM data skip marked rows.
2. Rows are upserted as they arrive (every 5,000 rows), so a re-read record is updated, never doubled. Memory
   grows with the number of records (their ids, about 100 bytes each), not their contents.
3. Columns other parts of GTM Stack fill are written when a row is new and never overwritten by a re-read: an
   approved merge (`merged_into`), attribution (`first_touch_id`), enrichment (`seniority`).
4. The high-water mark moves only when the whole run succeeds, and never past the run's start, so a failed run is
   repeated by the next one and a change made while a run reads is read by the next one.
5. Every run is recorded in `crm_sync_runs` (mode, times, status, loaded, skipped, marked deleted, the
   mapping digest, a fixed failure message). `status.json` is the monitor's contract: every run writes it with
   `last_ok_at` and `stale` (older than `--max-age-hours`, default 3), and `deletes_stale` when no full run has
   succeeded for two cycles. Before each full run the warehouse is copied to `warehouse.db.bak`.
6. Salesforce signs in with the OAuth client-credentials flow (`SALESFORCE_CLIENT_ID`,
   `SALESFORCE_CLIENT_SECRET`) and signs in again when the token expires mid-run, up to 3 more times a run. A
   ready `SALESFORCE_ACCESS_TOKEN` still works.
7. An optional TOML mapping file (`--mapping`) names, per CRM, which properties fill each warehouse field (a
   fallback chain, the first non-empty one wins, so a Clay-filled property can back up the standard one), open
   deal stage names, and industry-to-segment rules (`vertical=<name>`, which joins the engine's segments).
8. Still read-only by construction: the only new calls are reads, each declared, and the POST ones (HubSpot
   search and association reads, the Salesforce sign-in) are named one by one as reads the API takes as POST.

## Non-goals

Writes to the CRM. Running the scheduler itself. Pointing builds 2 to 5 at the synced warehouse (next PR). More
CRMs. Reading deletes incrementally (HubSpot archived records, Salesforce `getDeleted`); the daily full run
marks them.

## Design

**Modes.** `auto` runs full when an object has no mark, when the mapping digest differs from the last good
run's (rows read under two mappings must not sit side by side), or when the last good full run is older than
`full_every`. After a failed full run it waits `full_every / 4` before trying full again and runs incremental
meanwhile. `--mode incremental` with no marks runs full.

**Marks.** A full run sets each object's mark to the run's start. An incremental run sets it to the newest
modified time it read, capped at the run's start, and never moves it back. The next run reads from the mark
minus 10 minutes, because HubSpot's search index lags writes and a Salesforce transaction's `SystemModstamp`
can precede its commit.

**HubSpot incremental.** `POST /crm/v3/objects/{obj}/search`, `GTE` on `hs_lastmodifieddate` (contacts:
`lastmodifieddate`) in epoch milliseconds, sorted ascending, 200 a page. Search pages by offset over a live
order (an edit mid-run shifts the rest, so one record is skipped) and stops at 10,000 results, so search's own
cursor is never used. Each page asks again from the last modified time read (keyset paging); records at that
exact millisecond are read again and counted as `duplicate_id`. A page that ends inside one millisecond goes on
with that millisecond's records by id (`EQ` the time and `hs_object_id GT` the last id), so any number of records
stamped at once, such as a Clay bulk write, is read in full. Search returns no associations, so each
page's companies come from one v4 batch read: the primary company (type 1 for contacts, 5 for deals), else the
lowest id. A contact whose own `associatedcompanyid` is set needs no lookup. Search has its own rate limit (about
5 requests a second) and shares the portal's daily quota with Clay; the client honours `Retry-After` and backs
off on 429s.

**Salesforce incremental.** The same query with `WHERE SystemModstamp >= <time>`. The time is text this code
wrote and is checked again against the timestamp format before it joins the query. Mapped names are matched
without regard to case (as SOQL does) and never repeat a field the query already reads. The instance URL must
be a My Domain host (`*.my.salesforce.com`), since the client secret is sent there.

**Deletes.** Only a full run marks rows `deleted_in_crm_at`: those of this CRM (`hubspot:` / `salesforce:` ids)
the pull did not return, including records now skipped. Another CRM's rows are never touched, and no merge is
cleared. If a full run would mark more than 5 rows and either more than a tenth of what a table held before the
run or more than 500, it stops before marking anything (`SyncRefused`): a token that suddenly sees less, or
another portal, must not hide the warehouse. The rows it read are already upserted, which is safe.
A record that our own cleanup merged into one the pull did return doesn't count: a person approved that merge.
`--allow-large-delete` is the reviewed override. While full runs keep failing, incremental runs stay green, so
`status.json` sets `deletes_stale` after two cycles without a good full run.

**Clocks.** Marks come from this computer's clock and are compared with the CRM's times. Each run reads the CRM's
clock from its first reply's `Date` header, and if the two differ by more than 5 minutes (half the overlap) it
stops before moving any mark.

**Readers.** The warehouse runs in SQLite's WAL mode, so the other builds read while a sync writes.

**One run at a time.** `crm-sync` and `crm-import` take an `fcntl.flock` on `sync.lock`; a second run is
refused (exit 1) and leaves `status.json` to the run that holds it. The kernel releases the lock when the holder
exits or dies, so a crash never blocks later runs, and the next run closes a row the dead one left `running`.
`crm-import` refuses to replace a warehouse that has sync history.

**Mapping names are checked** against each CRM's naming rules, at most 5 per field, so a mapping file can change
which fields are read, never what a query does. They are not checked against the CRM's schema (that needs more
scopes). HubSpot leaves a property it doesn't know out of its reply, so the run counts, per mapped property, the
records that gave it a value and names any that gave none, on its output and in `status.json`.

**Tables.** Migration `007_crm_sync.sql` adds `crm_sync_state (crm, object, since)` and `crm_sync_runs`.
`warehouse.upsert` uses `INSERT ... ON CONFLICT (key) DO UPDATE`, which Postgres also accepts; the rest of
the sync (temp tables, the file lock) is SQLite and local-disk only.

**Logs.** Every printed line and `status.json` is a fixed template plus numbers and names from the mapping file;
an unexpected error is named by its type, never its text.

## Known limits

- Records deleted in the CRM stay in the warehouse until the next full run (24 hours by default).
- A HubSpot deal or contact re-linked to another company without any other change may keep its old company until
  the next full run, if HubSpot doesn't move its modified time; the live check will settle it.
- Rows marked `deleted_in_crm_at` are kept for good; a purge of old marks can come later.
- If a page's v4 association lookup partly fails, those records are written with no company until they are read
  again.
- Mapped fields take the first non-empty value, so a Clay text value such as `51-200` wins over an empty standard
  field and then reads as no number.
- Salesforce fields hidden by field-level security, or misspelled, fail the query (`INVALID_FIELD`). The ones an
  import can do without are then left out and named (`crm_reads.not_read`); any other stops it.
- Amounts stay in each deal's own currency. `crm_sync_runs` keeps every run (about 9,000 rows a year hourly).
- The scheduler, its alerting, and where `out/` lives are the company's choice; the runbook shows cron, launchd
  and a monitor check.
