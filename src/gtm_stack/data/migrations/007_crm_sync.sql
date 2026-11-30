-- Scheduled CRM sync. Each run is recorded; the high-water mark per object moves only when a whole run succeeds.
CREATE TABLE crm_sync_state (
    crm TEXT NOT NULL,
    object TEXT NOT NULL,
    -- where the next incremental run starts (ISO-8601 UTC): the newest last-modified time a successful run read,
    -- never later than that run's start
    since TEXT NOT NULL,
    PRIMARY KEY (crm, object)
);

-- One row per run. No record values, no tokens: counts and a fixed failure message only.
CREATE TABLE crm_sync_runs (
    run_id TEXT PRIMARY KEY,
    crm TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('full', 'incremental')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL CHECK (status IN ('running', 'ok', 'failed')),
    loaded INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    -- a digest of the field mapping the run used: a change forces a full run
    mapping TEXT NOT NULL DEFAULT '',
    detail TEXT
);

-- A record the CRM no longer has is marked, never removed, so a record that comes back keeps the merges, attribution
-- and enrichment on it. Readers of CRM data skip marked rows.
ALTER TABLE accounts ADD COLUMN deleted_in_crm_at TEXT;
ALTER TABLE contacts ADD COLUMN deleted_in_crm_at TEXT;
ALTER TABLE opportunities ADD COLUMN deleted_in_crm_at TEXT;
