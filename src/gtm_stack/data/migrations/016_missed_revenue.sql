-- The missed revenue list (docs/designs/17-missed-revenue.md): when each deal, company and lead was last talked to, as the
-- CRM or file says. `last_activity_at` is NULL when nothing is logged and 'unreadable' when a value is there but can't be
-- read, so "nobody talked to them" is never said because of a bad date.
ALTER TABLE accounts ADD COLUMN last_activity_at TEXT;
ALTER TABLE opportunities ADD COLUMN owner_id TEXT;
ALTER TABLE opportunities ADD COLUMN last_activity_at TEXT;
ALTER TABLE opportunities ADD COLUMN next_activity_at TEXT;
-- Salesforce says only whether any task or meeting is open and whether any is overdue, not when they are due.
ALTER TABLE opportunities ADD COLUMN has_open_task INTEGER;
ALTER TABLE opportunities ADD COLUMN has_overdue_task INTEGER;
-- An open deal's close date is a forecast; `closed_at` stays empty until it closes.
ALTER TABLE opportunities ADD COLUMN expected_close_at TEXT;
ALTER TABLE opportunities ADD COLUMN currency TEXT;

-- Everyone in the CRM: HubSpot's contacts, Salesforce's leads and contacts, and the people in CSV files. Unlike
-- `contacts` it holds people with only a phone number, and what each said about being called or emailed. No name, address
-- or number, only hashes.
CREATE TABLE leads (
    lead_id TEXT PRIMARY KEY,
    is_lead INTEGER NOT NULL CHECK (is_lead IN (0, 1)), -- 0: a Salesforce contact, or no create date to wait from
    account_id TEXT NOT NULL,
    company TEXT,            -- a Salesforce lead names its company but links to none
    role TEXT,
    status TEXT,
    owner_id TEXT,
    created_at TEXT NOT NULL, -- empty when there is none
    last_activity_at TEXT,
    next_activity_at TEXT,
    email_hash TEXT CHECK (email_hash IS NULL OR length(email_hash) = 64),
    phone_ids TEXT NOT NULL, -- each number's hash, as in stopped_ids, joined by commas; empty when there is none
    page_ids TEXT NOT NULL,  -- the same for their LinkedIn page, which only a file gives
    do_not_call INTEGER NOT NULL CHECK (do_not_call IN (0, 1)),
    email_opt_out INTEGER NOT NULL CHECK (email_opt_out IN (0, 1)),
    moved_on INTEGER NOT NULL CHECK (moved_on IN (0, 1)), -- converted, linked to a deal, or already a customer
    deleted_in_crm_at TEXT
);

-- When this CRM was last read in full or synced, so a list is never made from an old copy.
CREATE TABLE crm_reads (
    crm TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    no_calls_read INTEGER NOT NULL CHECK (no_calls_read IN (0, 1)) -- whether any "do not call" field was read
);

-- The first time each record was put on the list for each reason, and how it stood then. Kept in the business's own
-- database, which an import doesn't replace, and never overwritten, so a deal that comes back can be told apart.
CREATE TABLE revenue_listed (
    tenant TEXT NOT NULL,
    crm TEXT NOT NULL,
    record_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('quiet', 'lost', 'new_lead')),
    listed_at TEXT NOT NULL,
    stage TEXT,
    outcome TEXT,
    amount INTEGER,
    currency TEXT,
    person_sha256 TEXT,      -- a lead's address hash, so erasing the person removes the row
    PRIMARY KEY (tenant, crm, record_id, kind)
);
