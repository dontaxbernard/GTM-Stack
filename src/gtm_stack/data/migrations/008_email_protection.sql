-- Protecting the business's sending domain. Recipients and their domains are stored as hashes only.

-- The recipient's domain (hashed) on each message, so sends to one company can be capped per day.
ALTER TABLE email_sends ADD COLUMN to_domain_sha256 TEXT;

-- What happened after a message left: bounces, spam complaints, opt-outs and replies, from the provider's own
-- suppression lists or recorded by a person. Each event is taken once, so a re-sync never counts it twice.
CREATE TABLE email_events (
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('bounce_hard', 'bounce_soft', 'complaint', 'unsubscribe', 'reply')),
    to_sha256 TEXT NOT NULL,
    -- 1 once a person resumed the sender after this event: it no longer counts toward the next pause
    cleared INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant, provider, event_id)
);

-- Whole domains the business never emails (its customers, partners, competitors), as hashes of the domain.
CREATE TABLE email_domain_blocks (
    tenant TEXT NOT NULL,
    domain_sha256 TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (tenant, domain_sha256)
);

-- A sender paused because its bounce or complaint rate crossed the limit. Nothing is sent until a person resumes it.
CREATE TABLE email_pauses (
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (tenant, provider)
);
