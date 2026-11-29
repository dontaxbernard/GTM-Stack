-- Every inbound form or email submission, once, with what happened to it. The primary key makes a redelivery a
-- no-op. The address itself is never stored: only its hash and domain.
CREATE TABLE inbound_leads (
    submission_id TEXT PRIMARY KEY,
    channel TEXT NOT NULL,
    received_at TEXT NOT NULL,
    email_hash TEXT CHECK (email_hash IS NULL OR length(email_hash) = 64),
    domain TEXT,
    account_id TEXT,
    topic TEXT,
    score INTEGER,
    outcome TEXT NOT NULL,
    owner_id TEXT,
    duplicate_of TEXT REFERENCES inbound_leads (submission_id)
);

CREATE INDEX inbound_leads_by_person ON inbound_leads (email_hash, received_at);
