-- One row per lead whose first email was sent, so its follow-ups can go out on their days (docs/designs/
-- 11-follow-ups.md). `lead` is the planned lead as JSON (CRM ids, score and the copy of each step), never an address;
-- what was sent is in email_sends, by message id <account>.<contact>.<day>.
CREATE TABLE email_sequences (
    tenant TEXT NOT NULL,
    crm TEXT NOT NULL,
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    to_sha256 TEXT NOT NULL,
    started_at TEXT NOT NULL,
    lead TEXT NOT NULL,
    PRIMARY KEY (tenant, account_id, contact_id)
);
