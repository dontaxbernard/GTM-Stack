-- Loading a CSV file into the CRM (docs/designs/19-csv-to-crm.md): a write-back run (010) with saved files, whose changed
-- fields are in crm_writes, and the records it adds.
-- `files` is JSON: each saved file's name and SHA-256, checked again before anything is sent. `there` is JSON: the ids
-- of each kind of record the CRM held just before the first was sent, so one whose answer was lost can be told from them.
CREATE TABLE crm_loads (
    tenant TEXT NOT NULL,
    run_id TEXT NOT NULL,
    crm TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('planned', 'applying', 'applied', 'stopped')),
    files TEXT NOT NULL,
    there TEXT NOT NULL DEFAULT '{}',
    finished_at TEXT,
    PRIMARY KEY (tenant, run_id),
    FOREIGN KEY (tenant, run_id) REFERENCES crm_write_runs (tenant, run_id)
);

-- Each record to add. `item` names it in the run's saved plan, which holds its values. planned -> sending (journaled
-- before the call) -> added (told by the CRM) -> checked (read back whole), or `added_check` when the CRM holds something
-- else; `failed` was refused, `blocked` waits for a company that was not added, and `skipped_changed` came into the CRM
-- another way after the plan. `marks` are digests of what each of its rows said, so a later load knows them again.
CREATE TABLE crm_adds (
    tenant TEXT NOT NULL,
    run_id TEXT NOT NULL,
    crm TEXT NOT NULL,
    object TEXT NOT NULL CHECK (object IN ('accounts', 'contacts', 'opportunities')),
    position INTEGER NOT NULL,
    item TEXT NOT NULL,
    marks TEXT NOT NULL,
    record_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('planned', 'sending', 'added', 'checked', 'added_check', 'failed', 'blocked',
                                           'skipped_changed')),
    detail TEXT,
    at TEXT NOT NULL,
    PRIMARY KEY (tenant, run_id, object, item),
    FOREIGN KEY (tenant, run_id) REFERENCES crm_write_runs (tenant, run_id)
);
