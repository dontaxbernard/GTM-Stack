-- Each business's own outside accounts (enrichment, calendar, email, AI model). Only references to secrets are
-- stored ("env:APOLLO_API_KEY"), never a key. A provider starts disabled and is enabled only after a passing test.
CREATE TABLE integrations (
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('enrichment', 'calendar', 'email', 'llm')),
    secret_refs TEXT NOT NULL,
    settings TEXT NOT NULL DEFAULT '{}',
    priority INTEGER NOT NULL DEFAULT 100,
    enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    -- untested, ok or failed; enabling needs ok
    status TEXT NOT NULL DEFAULT 'untested',
    tested_at TEXT,
    detail TEXT,
    PRIMARY KEY (tenant, provider)
);

-- What happened to each integration, in order: connected, tested, enabled, disabled, disconnected. No secrets.
CREATE TABLE integration_events (
    event_id TEXT PRIMARY KEY,
    at TEXT NOT NULL,
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    event TEXT NOT NULL,
    detail TEXT
);

-- Company answers per provider, so a domain is paid for once per refresh window. Firmographics only.
CREATE TABLE enrichment_cache (
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    domain TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    found INTEGER NOT NULL CHECK (found IN (0, 1)),
    headcount INTEGER,
    funding_stage TEXT,
    PRIMARY KEY (tenant, provider, domain)
);
