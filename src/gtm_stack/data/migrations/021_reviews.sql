-- A change that waits for a manager's yes (docs/designs/21-manager-approval.md). `kind` is what asks for it ("cleanup"),
-- and `seal` ties the yes to exactly what was shown: another plan needs another yes. One row for each time someone
-- asked. It is answered once and never written over, so together with the runs it says who approved what, and when.
CREATE TABLE reviews (
    tenant TEXT NOT NULL,
    request_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    crm TEXT NOT NULL,
    run_id TEXT NOT NULL,
    seal TEXT NOT NULL,
    lists TEXT NOT NULL,          -- SHA-256 of the answered lists it was made from
    shown_sha256 TEXT NOT NULL,   -- of everything the manager's page shows
    items TEXT NOT NULL,          -- JSON: the ids of each change, in the order shown. No names
    manager TEXT NOT NULL,
    asked_by TEXT NOT NULL,
    asked_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('asked', 'approved', 'returned', 'replaced')),
    skipped TEXT,                 -- JSON: which of `items` the manager said no to
    note TEXT,
    answer TEXT,                  -- the signed answer, as it came
    signed_at TEXT,               -- by the clock of the manager's computer
    answered_at TEXT,             -- by this one's
    PRIMARY KEY (tenant, request_id)
);

-- What a manager signs with. `key` is worked out from their passcode, which is never kept. Empty until their first
-- answer, which sets it.
CREATE TABLE review_managers (
    tenant TEXT NOT NULL,
    name TEXT NOT NULL,
    salt TEXT NOT NULL,
    key TEXT,
    set_at TEXT,
    cleared_at TEXT,
    PRIMARY KEY (tenant, name)
);
