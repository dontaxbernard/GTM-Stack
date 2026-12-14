-- Commit the non-address export with the routing decisions. Only one unfinished run per CRM warehouse.
CREATE TABLE IF NOT EXISTS pending_briefs (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    run_id TEXT NOT NULL,
    tenant TEXT NOT NULL,
    payload TEXT NOT NULL
);
