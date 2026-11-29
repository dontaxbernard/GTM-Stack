-- Each run of the copilot's golden set against a business's own AI model. A model is turned on only when its latest
-- run for its current settings, on the current golden set and accepted prompt, passed the gate.
CREATE TABLE llm_evals (
    eval_id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    at TEXT NOT NULL,
    settings_sha256 TEXT NOT NULL,
    golden_sha256 TEXT NOT NULL,
    prompt_sha256 TEXT NOT NULL,
    pass_rate REAL NOT NULL,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    -- the golden case ids that failed, as a JSON list; never the model's answers
    failed_cases TEXT NOT NULL,
    detail TEXT
);

-- Copilot answers per model per day, counted against the model's daily_limit (the business pays for each).
CREATE TABLE llm_usage (
    tenant TEXT NOT NULL,
    provider TEXT NOT NULL,
    day TEXT NOT NULL,
    calls INTEGER NOT NULL,
    PRIMARY KEY (tenant, provider, day)
);
