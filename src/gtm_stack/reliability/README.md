# Integrations and pipeline reliability

A demo on generated data (no real companies, no keys). The warehouse is connected to two outside systems,
both mocks: a **billing system** it pulls invoices from, and an **email platform** it reads campaigns from and
hears "sent" webhooks from. Each call goes through one guarded client with retries. Each record is checked
where it enters the warehouse.

**Primary metric: records lost or doubled where outside data enters the warehouse, per run.** On the
2,000-account sample, a pipeline that tries each call once, keeps no record of webhooks it has seen and checks
no signatures would lose 200 billing rows, add 6 touches twice and accept 3 forged webhooks. With this build:
0 / 0 / 0 (`make reliability` prints it). The 6 bad items wait in the dead-letter queue with their reasons.

## The problem

Every earlier build read tables that the sample generator filled in. Real tables are filled by outside
systems, and those fail in ordinary ways: rate limits, 503s, timeouts, the same webhook delivered twice, a
forged or replayed webhook, a row with the wrong type. A pipeline that calls once and trusts the answer loses
records quietly, or applies them twice, and nobody hears about it.

Two gaps made this concrete. The latest billing month never arrived, so the data-quality freshness check failed.
And outbound never heard which emails were sent, so it would pick the same contacts again every morning.

**Internal customer:** engineering, and every GTM team that reads the warehouse.

## How it works

```text
billing (mock) --GET pages-->  Client --guard, retry, monitor--> row checks --> billing table
                                  \--failed page or bad row--> dead-letter queue --replay--> billing table
email (mock)   --GET campaigns--> Client --> known campaign ids
email (mock)   --POST webhook-->  signature + timestamp --> JSON + shape --> campaign, contact, account
                                  --> webhook_events (dedupe) + touches     bad --> dead-letter queue
                                                                            forged --> counted, alert R5
Monitor --> out/reliability_report.json, alert rules R1-R5
```

- **One client** (`src/gtm_stack/core/client.py`). It builds the guard's `Action` from the request it really
  sends. It retries 429, 5xx and timeouts with backoff and honours `Retry-After`. It sends an
  `Idempotency-Key` on writes. It counts every call. The real transport (`urllib`, standard library) speaks
  HTTPS only, refuses redirects and caps responses at 10 MB. A test fails if any other module opens a
  network connection.
- **The guard binds each operation to its URL** (new rule GG7), so a read declared for
  `https://billing.test/v1/invoices` cannot be pointed at another host or path.
- **Billing pull.** Page by page. A page that still fails after 4 attempts goes to the dead-letter queue,
  and the pull moves on. A replay then loads it. Each row is checked (shape, month, known account), and a bad
  row goes to the queue. Good rows load with `INSERT ... ON CONFLICT DO NOTHING`, so a re-run adds nothing.
- **Webhooks** (`src/gtm_stack/core/webhooks.py`). An HMAC-SHA256 signature over the timestamp and body,
  checked in constant time, with a five-minute window. Forged or replayed deliveries are counted, never
  stored, so nobody can grow the queue. A signed but bad event goes to the queue with only a hash of its
  body. The `webhook_events` primary key means a redelivery inserts nothing. A "sent" event becomes a touch.
- **Alerts.** R1 the queue is not empty, R2 a call failed, R3 more than 25% of attempts were retries, R4 a
  check at the warehouse entry failed, R5 a forged webhook arrived. The full rules are in the spec:
  [docs/designs/03-reliability.md](../../../docs/designs/03-reliability.md).

## Run it

```
make reliability
make demo
make test
```

`make reliability` runs this step alone (it rebuilds the warehouse first, so it can be re-run), and `make demo` runs
every step. `make test` runs ruff, mypy strict, pytest with 100% line + branch coverage.

Real mode does not exist yet: both systems are mocks, no keys are read, and the webhook signing key is a fixed
demo value. A live read-only check against the real email platform is a separate, gated step.

## Why this and not X

| Step | Choice | Why not the others |
| --- | --- | --- |
| HTTP | Standard library `urllib` behind one client | An HTTP library is not approved, and one GET and one POST do not need it. |
| Pulls and retries | Code | Airbyte and Prefect are excluded by the brief, and would call out without the guard. |
| Webhooks | Code, not n8n | Signature checks and dedupe must be tested; n8n is an exported file only here. A CRM workflow cannot see the warehouse. |
| Dedupe | A primary key in the warehouse | In-memory dedupe is lost on restart. |
| Retries | One shared client | A copy per build drifts. Builds 4 and 5 reuse this one. |
| Rules | Rules, not a model | Every rule here is a yes/no fact (signed, fresh, known). No model is needed or approved. |

## What this proves, and what it doesn't

It proves, on known plants, that no record is silently lost or applied twice. Every planted failure is
retried, replayed or dead-lettered. Every forged delivery is refused. The alerts fire for exactly the planted
problems, and a clean run fires none. It also proves that a contact the platform just emailed is not picked
again by outbound. It does not prove the client works against a real API's quirks: both systems are mocks, and
the dead-letter queue is one file with one writer (named as a shortcut in the code).

## What I learned

The first draft dead-lettered forged webhooks. That would let anyone on the internet grow the queue and keep
its alert on forever. Untrusted input is now counted, not stored. The first draft also gave queue items random
ids, so a re-run doubled the queue. That is the very bug this build exists to stop, so items are now keyed by
their content.

## How this connects to the GTM Engine

The engine already talks to the real email platform through its own read-only bridge. This build is the same
pattern, generalized: every call is guarded, audited and bound to its URL. Webhook touches land in the same
`touches` table where the engine's campaign shows up, under the engine's campaign id. Nothing here writes to the
engine.
