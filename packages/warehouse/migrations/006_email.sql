-- Every email GTM Stack handled for a business, in any mode (preview, draft, live). Recipients as hashes only.
-- A message id is handled at most once, so a retry can never send the same email twice.
CREATE TABLE email_sends (
    tenant TEXT NOT NULL,
    message_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    at TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('preview', 'draft', 'live')),
    to_sha256 TEXT NOT NULL,
    -- previewed, sending, drafted, sent, refused or failed
    status TEXT NOT NULL,
    detail TEXT,
    PRIMARY KEY (tenant, message_id)
);

-- The business's do-not-email list: opt-outs and bounces, as hashes of the address. Checked before every message.
CREATE TABLE email_suppressions (
    tenant TEXT NOT NULL,
    email_sha256 TEXT NOT NULL,
    at TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (tenant, email_sha256)
);
