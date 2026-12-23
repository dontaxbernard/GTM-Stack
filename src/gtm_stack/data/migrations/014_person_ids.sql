-- "Don't contact me again" holds by phone number and LinkedIn page too, and a LinkedIn message after someone accepts is
-- logged (docs/designs/15-by-hand-log.md).
--
-- person_ids: the phone numbers and LinkedIn pages seen beside each address in the business's files, all as hashes.
-- `list_sha256` is the hash the do-not-email list keeps for that address, which drops a +tag. Nothing is taken out when a later file
-- changes a number: the old one is still theirs.
CREATE TABLE person_ids (
    tenant TEXT NOT NULL,
    to_sha256 TEXT NOT NULL CHECK (length(to_sha256) = 64),
    list_sha256 TEXT NOT NULL CHECK (length(list_sha256) = 64),
    kind TEXT NOT NULL CHECK (kind IN ('phone', 'linkedin')),
    id_sha256 TEXT NOT NULL CHECK (length(id_sha256) = 64),
    PRIMARY KEY (tenant, to_sha256, kind, id_sha256)
);
CREATE INDEX person_ids_by_id ON person_ids (tenant, kind, id_sha256);

-- The ids of an erased person, kept for the same reason as their address's hash: so they are never contacted again.
CREATE TABLE stopped_ids (
    tenant TEXT NOT NULL,
    kind TEXT NOT NULL,
    id_sha256 TEXT NOT NULL CHECK (length(id_sha256) = 64),
    at TEXT NOT NULL,
    PRIMARY KEY (tenant, kind, id_sha256)
);

-- outreach_log again, with two more events: messaged and messaged_again, the LinkedIn messages sent after they accepted.
CREATE TABLE outreach_log_v2 (
    tenant TEXT NOT NULL,
    to_sha256 TEXT NOT NULL CHECK (length(to_sha256) = 64),
    channel TEXT NOT NULL CHECK (channel IN ('linkedin', 'phone', 'email')),
    event TEXT NOT NULL CHECK (event IN ('shown', 'sent', 'accepted', 'messaged', 'messaged_again', 'no_answer',
                                         'replied', 'interested',
                                         'not_interested', 'meeting', 'stop')),
    day TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL,        -- when it happened: the start of the day, when only a day was given
    logged_at TEXT NOT NULL, -- when it was recorded
    test TEXT,
    version TEXT,
    PRIMARY KEY (tenant, to_sha256, channel, event, day)
);
INSERT INTO outreach_log_v2 (tenant, to_sha256, channel, event, day, at, logged_at, test, version)
SELECT tenant, to_sha256, channel, event, day, at, logged_at, test, version FROM outreach_log;
DROP TABLE outreach_log;
ALTER TABLE outreach_log_v2 RENAME TO outreach_log;
