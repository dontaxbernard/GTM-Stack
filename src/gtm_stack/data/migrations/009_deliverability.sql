-- The do-not-email list in the shape the business exports and imports (docs/email.md, "Suppression list"): a reason
-- code, a scope, an optional expiry, where the entry came from, and a small JSON blob of non-personal detail (the
-- bounce code, the provider's event id). Addresses stay hashes: the address lowercased with any +tag removed, and
-- its domain lowercased with any leading www. removed. Opt-outs, complaints and hard bounces are always global and
-- never expire.
CREATE TABLE email_suppressions_v2 (
    tenant TEXT NOT NULL,
    email_sha256 TEXT NOT NULL CHECK (length(email_sha256) = 64),
    domain_sha256 TEXT CHECK (domain_sha256 IS NULL OR length(domain_sha256) = 64),
    reason TEXT NOT NULL CHECK (reason IN ('hard_bounce', 'soft_bounce', 'complaint', 'unsubscribe', 'manual')),
    scope TEXT NOT NULL DEFAULT 'global',
    expires_at TEXT,
    source TEXT NOT NULL DEFAULT 'manual',
    at TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}',
    CHECK (reason IN ('soft_bounce', 'manual') OR (scope = 'global' AND expires_at IS NULL)),
    PRIMARY KEY (tenant, email_sha256, scope)
);
INSERT INTO email_suppressions_v2 (tenant, email_sha256, reason, source, at)
SELECT tenant, email_sha256,
       CASE reason WHEN 'bounced' THEN 'hard_bounce' WHEN 'bounced (soft, repeated)' THEN 'soft_bounce'
                   WHEN 'complained' THEN 'complaint' WHEN 'unsubscribed' THEN 'unsubscribe' ELSE 'manual' END,
       CASE reason WHEN 'erasure' THEN 'erasure' ELSE 'manual' END,
       at
FROM email_suppressions;
DROP TABLE email_suppressions;
ALTER TABLE email_suppressions_v2 RENAME TO email_suppressions;

-- When the business last verified a contact's email address (ISO 8601, UTC). Outbound refuses a list with a
-- contact verified more than 180 days ago, or never, unless a person overrides it.
ALTER TABLE contacts ADD COLUMN last_verified_at TEXT;
