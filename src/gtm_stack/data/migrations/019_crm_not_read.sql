-- What the CRM's user may not see, so whoever works from the copy can say that it is not whole: a JSON object of table to
-- the fields left out, or to an empty list when none of that table's records could be read. Empty when all was read, and
-- null for a copy made before this was kept.
ALTER TABLE crm_reads ADD COLUMN not_read TEXT;
