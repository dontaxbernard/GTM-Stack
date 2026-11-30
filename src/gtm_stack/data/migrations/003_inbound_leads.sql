-- Every inbound form or email submission, once, with what happened to it. The primary key makes a redelivery a
-- no-op. The address and the message text are never stored: only the address's hash and domain, and a topic.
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
    route TEXT,
    slot TEXT,
    -- For a routed lead: pending_approval (no person's yes yet), failed, assigned (CRM has it, no hold yet) or
    -- done. Anything not done is retried.
    crm_status TEXT,
    duplicate_of TEXT REFERENCES inbound_leads (submission_id)
);

CREATE INDEX inbound_leads_by_person ON inbound_leads (email_hash, received_at);
