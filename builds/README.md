# Builds

Each build lands as its own pull request and reuses the shared packages.

1. `01_revenue_data`: warehouse, identity resolution, dedupe with merge guardrails, DQ scorecard, scheduled audits.
   See [its README](01_revenue_data/README.md)
2. `02_signal_outbound`: signals, enrichment (mock), scoring, routing, sequences, CRM sync (mock). See
   [its README](02_signal_outbound/README.md)
3. `03_reliability`: typed clients, webhooks, retry, idempotency, dead-letter queue, monitoring. See
   [its README](03_reliability/README.md)
4. `04_copilot_evals`: account research copilot with citations, full evals and drift, plus evals of the
   AI-written lesson write-ups from the engine's `/gtm` sessions. See [its README](04_copilot_evals/README.md)
5. `05_inbound_routing`: form and email intake, enrichment, scoring, routing with a latency budget and
   fallbacks, and a context packet for the rep. See [its README](05_inbound_routing/README.md)
