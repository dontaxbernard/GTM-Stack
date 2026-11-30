-- Scheduled CRM sync. Each run is recorded; the high-water mark per object moves only when a whole run succeeds.
CREATE TABLE crm_sync_state (
    crm TEXT NOT NULL,
    object TEXT NOT NULL,
    -- the newest last-modified time read in a successful run (ISO-8601 UTC); the next incremental run starts there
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
    detail TEXT
);
