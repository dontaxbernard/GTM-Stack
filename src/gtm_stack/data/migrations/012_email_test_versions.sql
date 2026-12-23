-- The version (A or B) of a named test each person is in, kept from their first touch on and never changed
-- (docs/designs/14-per-lead-copy.md). One row per person: nobody is in two tests. Addresses are kept as hashes.
CREATE TABLE email_test_versions (
    tenant TEXT NOT NULL,
    to_sha256 TEXT NOT NULL,
    test TEXT NOT NULL,
    version TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (tenant, to_sha256)
);
