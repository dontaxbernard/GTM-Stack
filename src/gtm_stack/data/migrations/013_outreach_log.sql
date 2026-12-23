-- What a person did by hand on LinkedIn or the phone, and how people answered on any channel (docs/designs/
-- 15-by-hand-log.md). One row per person, channel and event; `day` is empty except for no_answer, which can happen
-- on several days (the local day). `shown` is the last time the daily list put the person's text on screen, with the test version it
-- was for; later rows on that channel keep that version, or none when they can't be counted for one. An email reply is also
-- in email_events. No addresses,
-- names, phone numbers or message text: a person is the hash of their address.
CREATE TABLE outreach_log (
    tenant TEXT NOT NULL,
    to_sha256 TEXT NOT NULL CHECK (length(to_sha256) = 64),
    channel TEXT NOT NULL CHECK (channel IN ('linkedin', 'phone', 'email')),
    event TEXT NOT NULL CHECK (event IN ('shown', 'sent', 'accepted', 'no_answer', 'replied', 'interested',
                                         'not_interested', 'meeting', 'stop')),
    day TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL,        -- when it happened: the start of the day, when only a day was given
    logged_at TEXT NOT NULL, -- when it was recorded
    test TEXT,
    version TEXT,
    PRIMARY KEY (tenant, to_sha256, channel, event, day)
);
