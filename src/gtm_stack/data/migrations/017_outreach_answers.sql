-- Every answer on the day it was given (docs/results.md). outreach_log keeps the first of each and drops the opposite one,
-- which is right for deciding who to contact next, but a month's results need a second yes, and a yes that was later taken
-- back. Only answers recorded from here on: outreach_log still has the earlier ones. A person is the hash of their address.
CREATE TABLE outreach_answers (
    tenant TEXT NOT NULL,
    to_sha256 TEXT NOT NULL CHECK (length(to_sha256) = 64),
    channel TEXT NOT NULL CHECK (channel IN ('linkedin', 'phone', 'email')),
    event TEXT NOT NULL CHECK (event IN ('interested', 'not_interested', 'meeting', 'stop')),
    at TEXT NOT NULL,        -- when it happened: the start of the day, when only a day was given
    PRIMARY KEY (tenant, to_sha256, channel, event, at)
);
