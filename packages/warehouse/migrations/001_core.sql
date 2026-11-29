-- The shared account model. Plain SQL that runs on SQLite and Postgres. Timestamps are ISO-8601 UTC text.
CREATE TABLE segments (
    segment_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    rules TEXT NOT NULL,
    version INTEGER NOT NULL
);

CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY,
    domain TEXT NOT NULL,
    name TEXT NOT NULL,
    segment_id TEXT REFERENCES segments (segment_id),
    employees INTEGER,
    region TEXT,
    owner_id TEXT,
    source_ids TEXT NOT NULL,
    -- Merges never delete: the losing row points at the winner.
    merged_into TEXT REFERENCES accounts (account_id)
);

-- No foreign key on account_id here or below: orphans are found and reported by the data-quality checks,
-- not rejected at load, so a bad feed is visible instead of silently dropped.
CREATE TABLE contacts (
    contact_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    role TEXT,
    seniority TEXT,
    email_hash TEXT NOT NULL CHECK (length(email_hash) = 64)
);

CREATE TABLE signals (
    signal_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('funding', 'hiring', 'usage', 'onchain')),
    strength REAL NOT NULL,
    seen_at TEXT NOT NULL,
    source TEXT NOT NULL
);

CREATE TABLE touches (
    touch_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    contact_id TEXT,
    channel TEXT NOT NULL,
    campaign_id TEXT,
    arm_id TEXT,
    sequence_step INTEGER,
    at TEXT NOT NULL
);

CREATE TABLE opportunities (
    opp_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    stage TEXT NOT NULL,
    amount INTEGER,
    created_at TEXT NOT NULL,
    closed_at TEXT,
    outcome TEXT,
    loss_reason TEXT,
    first_touch_id TEXT
);

CREATE TABLE usage_daily (
    account_id TEXT NOT NULL,
    day TEXT NOT NULL,
    active_users INTEGER NOT NULL,
    key_events INTEGER NOT NULL,
    PRIMARY KEY (account_id, day)
);

CREATE TABLE billing (
    account_id TEXT NOT NULL,
    month TEXT NOT NULL,
    plan TEXT NOT NULL,
    mrr INTEGER NOT NULL,
    status TEXT NOT NULL,
    PRIMARY KEY (account_id, month)
);

CREATE TABLE engine_link (
    campaign_id TEXT NOT NULL,
    arm_id TEXT NOT NULL,
    segment_id TEXT,
    sealed_plan_id TEXT NOT NULL,
    verdict TEXT NOT NULL,
    lesson_id TEXT,
    PRIMARY KEY (campaign_id, arm_id)
);
