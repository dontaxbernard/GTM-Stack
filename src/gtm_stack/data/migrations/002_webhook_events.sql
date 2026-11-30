-- Webhook deliveries already applied. The primary key is the dedupe: a redelivery inserts nothing.
CREATE TABLE webhook_events (
    system TEXT NOT NULL,
    event_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (system, event_id)
);
