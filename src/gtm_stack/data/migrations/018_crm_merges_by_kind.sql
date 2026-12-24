-- Merges of contacts, deals and Salesforce leads beside companies (docs/designs/16-crm-cleanup.md). HubSpot numbers each
-- kind of record on its own, so company 7 and contact 7 are two records: the kind is part of the key. SQLite can't
-- change a key in place, so 015's table is rebuilt; every merge so far was of two companies.
CREATE TABLE crm_merges_v2 (
    tenant TEXT NOT NULL,
    run_id TEXT NOT NULL,
    crm TEXT NOT NULL,
    object TEXT NOT NULL CHECK (object IN ('accounts', 'contacts', 'leads', 'opportunities')),
    position INTEGER NOT NULL,
    keep_id TEXT NOT NULL,
    merge_id TEXT NOT NULL,
    result_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('declined', 'blocked', 'planned', 'sending', 'merged', 'merged_check',
                                           'failed', 'skipped_changed')),
    detail TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY (tenant, run_id, object, merge_id, keep_id),
    FOREIGN KEY (tenant, run_id) REFERENCES crm_write_runs (tenant, run_id)
);
INSERT INTO crm_merges_v2 SELECT tenant, run_id, crm, 'accounts', position, keep_id, merge_id, result_id, status, detail,
    at FROM crm_merges;
DROP TABLE crm_merges;
ALTER TABLE crm_merges_v2 RENAME TO crm_merges;
