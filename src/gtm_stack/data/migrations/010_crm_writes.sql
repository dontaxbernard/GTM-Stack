-- CRM write-back (docs/designs/09-crm-writeback.md). The integrations kind check now allows crm_write, so the table
-- is rebuilt as 009 rebuilt email_suppressions (SQLite can't change a CHECK in place; nothing references it).
CREATE TABLE integrations_v2 (
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('enrichment', 'calendar', 'email', 'llm', 'crm_write')),
    secret_refs TEXT NOT NULL,
    settings TEXT NOT NULL DEFAULT '{}',
    priority INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    -- untested, ok or failed; enabling needs ok
    status TEXT NOT NULL DEFAULT 'untested',
    tested_at TEXT,
    detail TEXT,
    PRIMARY KEY (tenant, provider)
);
INSERT INTO integrations_v2 SELECT tenant, provider, kind, secret_refs, settings, priority, enabled, status, tested_at,
    detail FROM integrations;
DROP TABLE integrations;
ALTER TABLE integrations_v2 RENAME TO integrations;

-- One row per preview, apply or undo. `account` is the CRM account the preview read (HubSpot portal id, Salesforce
-- org host): a run is applied or undone only on that account. Kept at disconnect, like the send log.
CREATE TABLE crm_write_runs (
    tenant TEXT NOT NULL,
    run_id TEXT NOT NULL,
    crm TEXT NOT NULL,
    account TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('write', 'undo')),
    undo_of TEXT,
    made_at TEXT NOT NULL,
    settings_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('previewed', 'applying', 'applied', 'stopped')),
    dropped INTEGER NOT NULL DEFAULT 0,
    approved_by TEXT,
    approved_at TEXT,
    counts TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (tenant, run_id)
);

-- Each field a run plans to change, journaled before its batch is sent: planned -> sending -> written or failed,
-- or skipped_changed when someone changed it after the preview; written (or sending) -> undone by an applied undo.
-- Values are the canonical text of the business's own CRM data (NULL is empty); `detail` is the CRM's error code.
CREATE TABLE crm_writes (
    tenant TEXT NOT NULL,
    run_id TEXT NOT NULL,
    crm TEXT NOT NULL,
    object TEXT NOT NULL CHECK (object IN ('accounts', 'contacts', 'opportunities')),
    record_id TEXT NOT NULL,
    field TEXT NOT NULL,
    before TEXT,
    after TEXT,
    status TEXT NOT NULL CHECK (status IN ('planned', 'sending', 'written', 'failed', 'skipped_changed', 'undone')),
    detail TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY (tenant, run_id, object, record_id, field),
    FOREIGN KEY (tenant, run_id) REFERENCES crm_write_runs (tenant, run_id)
);
