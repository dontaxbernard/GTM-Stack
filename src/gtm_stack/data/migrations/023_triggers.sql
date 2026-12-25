-- What has changed at the companies the business wants to sell to (docs/triggers.md): one row for each change seen on one
-- page. `site` is the company's website domain, which is how it is known everywhere here. A day may be a month
-- ("2026-11"). Notes are about companies; the docs ask for no names of people.
CREATE TABLE trigger_sightings (
    tenant TEXT NOT NULL,
    site TEXT NOT NULL,
    kind TEXT NOT NULL,        -- one of outbound.triggers.WRITTEN, with 'none': looked, and nothing was there
    source_url TEXT NOT NULL,  -- empty when no page shows it, which earns no points
    who TEXT NOT NULL,         -- which rep, job territory or complaint, in lower case; empty for the other kinds
    who_shown TEXT NOT NULL,   -- the same as the file wrote it
    account TEXT NOT NULL,
    happened_on TEXT NOT NULL, -- empty when the page gives no date
    seen_on TEXT NOT NULL,     -- the last time someone looked
    what TEXT NOT NULL,
    years_there INTEGER,
    ruled_out TEXT NOT NULL,   -- why a person decided it doesn't count; empty when it does
    cause TEXT NOT NULL,       -- what it came from, in lower case: changes with one cause count once
    added_at TEXT NOT NULL,    -- when this change was first recorded
    PRIMARY KEY (tenant, site, kind, source_url, who)
);

-- What a person did about a company on the list.
CREATE TABLE trigger_accounts (
    tenant TEXT NOT NULL,
    site TEXT NOT NULL,
    contacted_on TEXT,
    contact_noted_at TEXT,     -- when that was written down: what is recorded later is new to them
    held_why TEXT,             -- on hold until a person settles this
    left_alone_on TEXT,        -- not a fit, or they asked not to be contacted
    PRIMARY KEY (tenant, site)
);
