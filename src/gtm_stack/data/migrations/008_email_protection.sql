-- Protecting the business's sending domain. Recipients and domains are stored as SHA-256 hashes only (pseudonymous:
-- a hash of a known address or domain can be matched, so the warehouse still holds personal data).

-- The recipient's company (the hash of its registrable domain; NULL for webmail), so sends to one company can be capped.
ALTER TABLE email_sends ADD COLUMN to_domain_sha256 TEXT;
CREATE INDEX email_sends_company ON email_sends (tenant, to_domain_sha256, at);
CREATE INDEX email_sends_recipient ON email_sends (tenant, to_sha256);

-- What happened after a message left: bounces, spam complaints, opt-outs and replies, from the provider's own
-- lists or recorded by a person. Each event is taken once, so a re-sync never counts it twice.
CREATE TABLE email_events (
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    event_id TEXT NOT NULL,
    at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('bounce_hard', 'bounce_soft', 'complaint', 'unsubscribe', 'reply')),
    to_sha256 TEXT NOT NULL,
    -- 1 when the event never counts toward a pause: dealt with by a resume, or from a list entry with no usable time
    cleared INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (tenant, provider, event_id)
);
CREATE INDEX email_events_recipient ON email_events (tenant, to_sha256, kind, at);
CREATE INDEX email_events_kind ON email_events (tenant, kind, at);

-- Whole domains the business never emails (its customers, partners, competitors), as hashes of the domain.
CREATE TABLE email_domain_blocks (
    tenant TEXT NOT NULL,
    domain_sha256 TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (tenant, domain_sha256)
);

-- Sending paused for the whole business because the bounce or complaint rate crossed the limit. Nothing is sent,
-- from any provider, until a person resumes it.
CREATE TABLE email_pauses (
    tenant TEXT NOT NULL PRIMARY KEY,
    provider TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT NOT NULL
);
