-- CRM cleanup (docs/designs/16-crm-cleanup.md): a write-back run (010) with saved before and after files, and merges.
-- `files` is JSON: each saved file's name and SHA-256, checked again before anything is sent.
CREATE TABLE crm_cleanups (
    tenant TEXT NOT NULL,
    run_id TEXT NOT NULL,
    crm TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('planned', 'applying', 'applied', 'stopped')),
    files TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY (tenant, run_id),
    FOREIGN KEY (tenant, run_id) REFERENCES crm_write_runs (tenant, run_id)
);

-- Each pair a person said yes or no to. `declined` is a no, kept so next month's list starts from it. A yes goes
-- planned -> sending (journaled before the call) -> merged, failed or skipped_changed; `merged_check` was merged but
-- something it should hold was not found; `blocked` was never tried. `result_id` is the record the CRM kept: it can be
-- a new id. A merge can't be undone.
CREATE TABLE crm_merges (
    tenant TEXT NOT NULL,
    run_id TEXT NOT NULL,
    crm TEXT NOT NULL,
    position INTEGER NOT NULL,
    keep_id TEXT NOT NULL,
    merge_id TEXT NOT NULL,
    result_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('declined', 'blocked', 'planned', 'sending', 'merged', 'merged_check',
                                           'failed', 'skipped_changed')),
    detail TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY (tenant, run_id, merge_id, keep_id),
    FOREIGN KEY (tenant, run_id) REFERENCES crm_write_runs (tenant, run_id)
);
