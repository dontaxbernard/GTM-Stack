# Build 3: integrations and pipeline reliability

Status: draft 3, revised after EGM review (summary at the end). Governed by Ponytail (below): the smallest
change that solves the problem. Every known limit is named in a code comment of the form
`shortcut: <the limit>, <when to upgrade>`.

Build 3 in [builds/README.md](../../src/gtm_stack/README.md) is `03_reliability`: typed clients, webhooks, retry,
idempotency, dead-letter queue and monitoring. This spec wires Build 1's warehouse to two outside systems,
both mocks in the demo: a billing system it pulls from, and an email platform it reads from and hears
webhooks from. One live read-only call to the real email platform is gated on the owner's go
([Live proof](#live-read-only-proof-gated)).

## Words used here

- **Ponytail**: the house coding rule (DietrichGebert/ponytail at `ebd8654`, full mode): the smallest change
  that solves the whole problem, with every known limit named.
- **EGM**: the Elephant-Goldfish Model spec review (google/elephant-goldfish-model at `4693375`): fresh
  reviewers read the spec with no prior context.
- **The brief**: the owner's project brief. It locks the tools: Python standard library plus approved dev
  tools, SQLite with Postgres-compatible SQL, mock outside systems, no Airbyte or Prefect, n8n as an exported
  file only, no HTTP library.
- **The engine**: the GTM Engine, a separate private repo this stack is built around (read-only here).
- **Outside system**: anything the stack calls or hears from over the network. Here: `billing` and `email`.
- **`gtm_guard`** ([packages/gtm_guard](../../src/gtm_stack/core/__init__.py)): the shared fail-closed check for
  outside calls. "Fail-closed" means anything unexpected is refused. It checks an `Action` (system,
  operation, HTTP method, target URL, body keys) against a `Policy`. Rule GG5: a declared read is allowed.
  Rule GG6: a declared write waits for a person's yes. Anything undeclared is refused. Every decision is
  audited with system, operation, method, URL path and decision: never query strings, headers or payloads.
  It already has `with_retry`, `Backoff`, `idempotency_key` and `DeadLetterQueue`; nothing calls them yet.
- **`dq_checks`** ([packages/dq_checks](../../src/gtm_stack/quality/checks.py)): data checks. A **suite** is a
  named list of check results; it passes only if every check passes.
- **Seam**: the point where outside data enters the warehouse. Each seam checks data before loading it.
- **Transient failure**: worth retrying: HTTP 429, 500, 502, 503, 504, a timeout, or a dropped connection.
  Any other non-2xx status is **permanent** and is not retried.
- **DLQ**: the dead-letter queue (`gtm_guard.DeadLetterQueue`): a JSON file of failed items, each with a
  reason. Failed pages leave it when a replay loads them; other items stay until a person clears them.
- **Touch**: one row in `touches` ([001_core.sql](../../src/gtm_stack/data/migrations/001_core.sql)): one email
  sent to one contact. Build 2 skips any contact touched in the last 30 days.
- **Email hash**: SHA-256 of the lowercased, trimmed address (`sample_data.email_hash`). Contacts store only it.
- **`AS_OF`**: the fixed "now" of the sample data, 2026-11-29 12:00 UTC.
- **Webhook delivery**: one HTTP POST the email platform sends: a JSON body and two headers, `X-Timestamp`
  (Unix seconds, ASCII digits) and `X-Signature` (`sha256=` and the hex HMAC-SHA256 of
  `"<X-Timestamp>.<body>"` with the shared secret).
- **Lost**: an authenticated record (a billing row, or a webhook delivery that passed its signature check) that
  is neither in the warehouse nor in the DLQ. Unauthenticated deliveries are untrusted: they are counted and
  alerted on (R5), never stored.
- **Doubled**: a record applied to the warehouse more than once.

## Problem

Every build so far reads tables that `sample_data` filled in. Real tables are filled by outside systems that
fail in ordinary ways: rate limits, 503s, timeouts, the same webhook delivered twice, a forged or replayed
webhook, a row with the wrong type. A pipeline that calls once and trusts the answer loses records quietly or
applies them twice, and nobody hears about it.

Two gaps in the warehouse make this concrete:

- `late_billing`: the latest billing month (`2026-11-01`) never arrived, so Build 1's billing freshness check
  fails. Nothing fetches it.
- [Build 2's README](../../src/gtm_stack/outbound/README.md): emails sent are never saved as touches, so
  once sends are real, each morning's outbound run would pick the same contacts again.

**Internal customer:** engineering, and every go-to-market (GTM) team that reads the warehouse.

## Primary metric

**Records lost or doubled at the seams, per run**, from the mocks' answer key. Every record a mock sends must
end up in the warehouse exactly once, or in the DLQ with a reason.

"Before" is what a pipeline without this build would do on the same plants. It is computed from the answer
key, not run, and each number names its assumption:

- A single try per page loses the 200 good rows on the 4 pages whose first try fails.
- A handler that gives each delivery a new touch id (no event-id dedupe) adds the 6 redeliveries as 6 extra
  touches.
- A handler that does not check signatures accepts the 3 forged or replayed deliveries.

After this build: 0 lost, 0 doubled, 0 forged accepted. The 6 bad items wait in the DLQ with reasons, and
the 3 forged deliveries are counted and alerted on. Billing freshness goes from fail to pass.

## Goals

1. One typed client handles every outside call. It builds the guard's `Action` from the request it really
   sends. It retries transient failures with backoff. It sends an idempotency key on writes. It records every
   call in a monitor.
2. The guard checks each operation's host and path, not just its name (new rule GG7).
3. A billing pull fetches the missing month page by page, checks every row, loads good rows exactly once,
   and dead-letters the rest.
4. A webhook receiver refuses forged or replayed deliveries, ignores duplicates, checks each event, and saves
   "sent" events as touches.
5. Monitoring produces alerts as output: a report file and a list of fired rules.
6. DLQ replay: a page that failed while the billing system was down lands once it answers again.
7. The demo proves all of this against planted problems, shows a sent email stops Build 2 picking that
   contact again, and shows a clean run fires no alert.

## Non-goals

- No web server. The receiver is a function taking headers and body; a future HTTP handler calls it.
- No CRM writes in the demo. The client supports writes (approval, idempotency key), proven in tests.
- Build 2's enrichment and CRM mocks are not moved onto the client. They are in-process mocks with no URL;
  their shortcut comments now name the client as the upgrade for when they become real HTTP APIs.
- No jitter in backoff (the demo must give the same numbers every run).
- Event kinds other than `email_sent` are recorded, not acted on (Build 5 uses replies).
- No DLQ "resolve" step: an item leaves only by a successful replay, so R1 keeps firing until a person
  clears the file (`shortcut: no resolve call, add one when a person works the queue`).
- No secret is read in the demo. The mock webhook secret is a fixed demo value in code, named as such.

## Design

```text
billing (mock) --GET pages--> gtm_guard.client.Client --> reliability.pull_billing --> billing table
                                    |                          \-- failed page or bad row --> DLQ
                                    |                    reliability.replay_billing <-- DLQ
email (mock)   --GET campaigns--> Client --> reliability.campaigns --> known campaign ids
email (mock)   --POST webhooks--> reliability.receive (gtm_guard.webhooks.verify first)
                                    --> webhook_events + touches        (bad event --> DLQ,
                                                                          forged --> counted only)
gtm_guard.client.Monitor --> out/reliability_report.json, alert rules R1-R5
```

### 1. The client (`gtm_guard.client.Client`)

`Client.call(operation, method, path, params=, body=)` does, in order:

1. Builds the request: URL = `base_url + path`, plus URL-encoded `params`; body = compact sorted JSON.
2. Builds the `Action` from that request: same method and full URL, body keys as `payload_keys`. Before this
   build the guard checked an `Action` the caller described, which could differ from what was sent.
3. Runs the guard once, through `guard.guarded`. A refusal sends nothing.
4. On a method other than GET or HEAD, adds `Idempotency-Key: idempotency_key(action, body or {})`. The key
   is the same on every retry. (`shortcut: the server must honour the header, check each real API's
   docs when it is wired`.)
5. Sends with `with_retry`. A transient status becomes a `TransientError` carrying the `Retry-After` seconds.
6. Records the call in the monitor (attempts, and `ok`, `failed` or `refused`), then returns a 2xx
   response or raises `CallFailed`.

`UrllibTransport` is the real transport (standard library, default verifying TLS context). It sends only to
`https://` URLs (plain `http` only to `127.0.0.1` or `localhost`, for tests), refuses redirects (a redirect
could reach a host the guard never saw; the 3xx comes back as a response, so the call fails), reads at most
10 MB (more raises `ValueError`: a permanent failure, no partial body), and maps timeouts and connection
errors to `TransientError`. HTTP error statuses come back as responses.

No other module may open a network connection. A test scans `packages`, `builds` and `scripts` for
`import`/`from` of `urllib.request`, `urllib` (as `from urllib import request`), `http.client`, `socket`,
`ssl`, `smtplib`, `ftplib`, `requests`, `httpx` and `aiohttp`. Only `gtm_guard/client.py` may have one.

### 2. Host and path binding (`gtm_guard` rule GG7)

`Policy` gains `targets: Mapping[str, str]`, from `"system.operation"` to a URL prefix such as
`"https://billing.test/v1/invoices"`. When a policy declares any target, a call whose operation has no
target, or whose URL does not match its target (same scheme and host, and the path equals the prefix path or
continues it after a `/`), is refused with GG7 ("target not declared"). GG7 runs after GG3 (undeclared operation)
and before GG4, GG5 and GG6. Policies with no targets (Builds 1 and 2) behave as before. `..` in a path is
refused.

### 3. Retry and Retry-After (`gtm_guard.with_retry`)

`with_retry` reads `getattr(err, "retry_after", None)` from the caught error (duck-typed, so `gtm_guard` does
not import `client`). The wait before attempt `n + 1` (counting from 0) is
`max(backoff.delay(n), retry_after or 0)`. If `retry_after` is above `backoff.max_delay`, it does not wait
or retry: it raises the error at once, so the call fails and the item can be replayed later. Retrying before
the server's wait is over only burns attempts.

### 4. Monitoring (`gtm_guard.client.Monitor`)

Per `system.operation`: `calls`, `attempts`, `ok`, `failed`, `refused`. Named counters (`count(name)`), used
for forged webhooks. Per seam: the suite name and pass or fail. Retries are attempts minus calls that sent
anything. `alerts(dlq_depth)` returns the rules that fire, in order:

| Rule | Fires when |
| --- | --- |
| R1 `dlq_not_empty` | the DLQ holds any item |
| R2 `calls_failed` | any call ended `failed` |
| R3 `retry_rate` | retries / attempts over all calls is above 0.25 |
| R4 `seam_failed` | any seam suite failed |
| R5 `webhooks_forged` | any delivery failed its signature or timestamp check |

`report(dlq_depth)` returns `{"calls": {...}, "counters": {...}, "seams": [{"name", "passed"}],
"dlq_depth": n, "alerts": [...]}`: counts and names only, no URLs, headers or payloads. The monitor is kept
in `gtm_guard` so Build 5 reuses it.

### 5. Webhook signatures (`gtm_guard.webhooks`)

- `sign(secret, timestamp, body)` returns `"sha256=" + hex(HMAC-SHA256(secret, timestamp + "." + body))`.
- `verify(secret, headers, body, now=, tolerance=5 minutes)` returns `None` when good, else the reason:
  `missing signature`, `bad timestamp` (not ASCII digits), `stale timestamp` (more than `tolerance` from
  `now`, either way), `bad signature`. Header names are case-insensitive. Comparison is constant-time
  (`hmac.compare_digest`). A secret shorter than 16 bytes raises `ValueError`: an empty secret must never
  verify anything.

### 6. Billing pull (`reliability.pull_billing`)

Declared read `billing.list_invoices`, target `https://billing.test/v1/invoices`. Request: `GET` with
`month=2026-11` and `page=N`, from page 1. Response: `{"rows": [...], "next_page": int | null}`.

- A page that raises `CallFailed` goes to the DLQ as `{"kind": "billing_page", "month": "2026-11", "page":
  N}` with the reason `CallFailed.reason`, and the pull goes on to page `N + 1`. (`shortcut: page numbers
  are assumed contiguous and the last page is known from the plan's page count, switch to the API's cursor
  when a real billing API is wired`.)
- A response that is not `{"rows": list, "next_page": int or null}` is dead-lettered the same way with the
  reason `bad page shape`.
- The page's seam suite runs on all its rows: `dq.run_suite("billing seam", [dq.schema_valid_rate(rows,
  BILLING_SCHEMA, min_rate=1.0), dq.referential(rows, accounts, fk="account_id", pk="account_id")])`, where
  `BILLING_SCHEMA = {"account_id": str, "month": str, "plan": str, "mrr": int, "status": str}`. The result
  goes to the monitor, so a page with any bad row fires R4.
- Each row is then checked in this order, and the first failure sends it to the DLQ as
  `{"kind": "billing_row", "row": row}`: `bad row shape` (schema), `wrong month` (not `2026-11-01`),
  `unknown account`.
- Good rows load with `warehouse.load(conn, "billing", rows, skip_existing=True)`: `INSERT ... ON CONFLICT
  DO NOTHING` (SQLite and Postgres both accept it), returning the rows actually inserted (`total_changes`
  before and after). The default `load` path does not change.

### 7. Campaigns read (`reliability.campaigns`)

Declared read `email.list_campaigns`, target `https://email.test/v1/campaigns`. Returns `[{"id": str, ...}]`;
only the ids are kept. Any other shape raises `CallFailed(status=0, reason="bad campaigns shape")`, and the
demo step fails. This is the call the live proof makes.

### 8. Webhook receiver (`reliability.receive`)

`receive(conn, headers, body, *, secret, now, campaigns, contacts, accounts, dlq, monitor)` returns one of
`touch`, `recorded`, `duplicate`, `forged`, `refused`. `contacts` maps email hash to the contact row;
`accounts` is the set of account ids. Checks, in order:

1. Body over 1 MB, or `webhooks.verify` fails: the delivery is untrusted. Nothing is stored, the monitor
   counts `webhooks_forged`, and it returns `forged`. Anyone can send these, so they must not grow the DLQ.
2. Body parses as a JSON object: else `malformed json`.
3. Event matches `EVENT_SCHEMA` (`event_id`, `kind`, `campaign_id`, `email_hash`, `at`: str; `sequence_step`:
   int; `arm_id`: str or null): else `bad event shape`.
4. `campaign_id` in `campaigns`: else `unknown campaign`.
5. `email_hash` in `contacts`: else `unknown contact`.
6. The contact's `account_id` in `accounts`: else `orphan contact`.

A refusal at steps 2-6 goes to the DLQ as `{"kind": "webhook", "body_sha256": ..., "event_id": ...}`
(event id only when the body parsed), never the raw body. Those deliveries were signed by the platform, so a
person should see them.

Then, in one transaction: insert `('email', event_id, kind, at)` into `webhook_events` with
`ON CONFLICT DO NOTHING`. If nothing was inserted, return `duplicate`. If `kind` is `email_sent`, insert the
touch (`touch_id = "wh-" + event_id`, the contact's `account_id` and `contact_id`, channel `email`, and the
event's campaign, arm, step and `at`) and return `touch`; else return `recorded`.

`ingest(conn, deliveries, ...)` calls `receive` for each delivery and returns a `Counter` of outcomes.

New migration `002_webhook_events.sql`:

```sql
-- Webhook deliveries already applied. The primary key is the dedupe: a redelivery inserts nothing.
CREATE TABLE webhook_events (
    system TEXT NOT NULL,
    event_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    at TEXT NOT NULL,
    PRIMARY KEY (system, event_id)
);
```

### 9. DLQ

- `DeadLetterQueue.put(item, reason)` now uses a content key: the SHA-256 of the item's sorted JSON. Putting
  the same item again replaces its reason and adds nothing, so a re-run does not double the queue.
- `shortcut: one JSON file rewritten on each put, with no lock, so only one writer may run at a time; move
  it to a warehouse table when a second writer (a live webhook handler) exists`.
- `reliability.replay_billing` retries every `billing_page` item with the same client and the same page
  handling (`DeadLetterQueue.replay`). It leaves the queue only if the page loads. `billing_row` and
  `webhook` items stay: they do not get better on their own.

### 10. The mocks and the planted problems (`reliability.plan`)

`plan(tables, *, plants=True, sent_to=()) -> Plan` builds what the mocks serve, and the answer key, from the
warehouse tables. Same input, same plan, every run.

#### Billing

The `2026-11-01` row for every account with a `2026-10-01` row, copying its plan, MRR and status: 400 rows on
the sample (the planted warehouse lacks them; the clean one already has them, so a clean pull inserts 0 and
the check is on what the warehouse holds). With plants, two bad rows are inserted at 0-based positions 10
and 330 of the list (pages 1 and 7): a copy of row 0 with `mrr` as the text `"2000"`, and a copy of row 1
with `account_id` `acc-gone-billing`. 50 rows per page: 402 rows, 9 pages.

Failure script: each entry is one response before the real one. `MockBilling(plan)` keeps a per-page count
of responses served, so each scripted failure is used once.

| Page | Before the good response | What happens |
| --- | --- | --- |
| 2 | 503 | 1 retry |
| 3 | 429 with `Retry-After: 3` | 1 retry after a 3 s wait (simulated) |
| 5 | timeout, timeout | 2 retries |
| 6 | 503 x5 | 4 attempts fail, so the page goes to the DLQ. In the one replay call, the first attempt gets the fifth 503 and the retry lands it |

Good rows on pages 2, 3, 5 and 6: 200 (the "before" loss).

#### Email

`MockEmail(plan)` serves campaigns (the distinct `campaign_id`s in `touches`:
`dec-20261104-question-subjects-k2p9`); its first response is a 503. Deliveries, in this order:

1. One `email_sent` event for each of the first 60 touches by `touch_id` whose contact's account exists:
   `event_id = "evt-" + touch_id`, the touch's campaign and arm, step `min(3, sequence_step + 1)`, `at` =
   `AS_OF` minus one hour. These contacts were already touched by the engine's campaign, so this adds a
   second send, not a doubled record.
2. One `email_sent` event for each contact in `sent_to` (the demo passes the first 5 contacts Build 2 picked):
   `event_id = "evt-lead-" + contact_id`, the first campaign id, `arm_id` null, step 1, `at` as in (1).
3. With plants: redeliveries of events 1-6 of (1), byte for byte; one `email_replied` event (a copy of the first event
   with `event_id` `evt-reply-1`); then the bad
   deliveries: 2 bad signatures (one signed with another secret, one with the body changed after signing),
   1 stale timestamp (one hour old), 1 malformed JSON, 1 missing `email_hash`, 1 unknown campaign, 1 unknown
   contact (a hash of `nobody@example.test`). The last four are signed correctly.

Every delivery has `X-Timestamp` = `AS_OF` unless planted stale; `now` is `AS_OF`. Only `X-Timestamp` is
checked for staleness, never the event's `at`.

#### Answer key (2,000 accounts, planted)

| Measure | Value |
| --- | --- |
| billing rows in the warehouse for `2026-11-01` | 400 |
| billing rows in the DLQ | 2 (`bad row shape`, `unknown account`) |
| billing pages in the DLQ after replay | 0 |
| webhook touches (`wh-`) | 65 |
| duplicates | 6 |
| recorded only | 1 |
| forged (counted, not stored) | 3 |
| webhooks in the DLQ | 4 (`malformed json`, `bad event shape`, `unknown campaign`, `unknown contact`) |
| DLQ items | 6 |
| alerts | R1, R2, R3, R4, R5 |
| "before": lost / doubled / forged accepted | 200 / 6 / 3 |

With `plants=False`, on a clean warehouse: no failures, no bad rows, no extra deliveries. Expected: 400 rows
held, 65 touches, 0 DLQ items, no alerts.

### 11. Build 2's loop

The 5 contacts in `sent_to` were picked by Build 2. After their `email_sent` events land, Build 2's
`build_leads` run again must pick none of them (they now fall under `recently_touched`). This is the proof
that a sent email stops a re-pick. Build 2's README then says what still blocks its n8n file: a live webhook
handler and approved CRM writes.

## Live read-only proof (gated)

Not built or run until the owner says go in this build. Plan: the same `campaigns()` call through
`UrllibTransport` against the real email platform's API, under a policy that declares only
`email.list_campaigns` as a read with that API's campaigns URL as its target, so the guard refuses any other
operation, path, host or method. It prints the number of campaigns and the guard's audit record, saves
nothing, and goes in the PR's "Verified" section. The credential is the email platform's API key. The engine
already has a tested read-only bridge to this platform; this repo cannot read the engine from a cloud
session, so how the key is supplied (and from which machine) is settled with the owner before the run. If
that is unclear, the run does not start and the owner is asked.

## Alternatives considered

| Option | Trade-off |
| --- | --- |
| An HTTP library (requests, httpx) | Nicer API and connection pooling, but a new dependency the brief does not allow; `urllib` covers one GET and one POST. |
| Airbyte or Prefect for pulls and retries | Ready-made connectors and run history, but excluded by the brief, and they would call out without the guard. |
| n8n for webhooks | Fast to wire, but signature checks and dedupe would live in untested nodes; n8n is an exported file only here. |
| Dedupe in memory | Simple, but lost on restart. The `webhook_events` primary key survives restarts. |
| Upsert billing rows | Would overwrite a row with a later, possibly wrong copy. Insert-if-absent keeps the first good row; corrections are a person's call. |
| DLQ as a warehouse table | Concurrency-safe, but a second storage path for the queue that already exists. Named as a shortcut. |
| Webhook auth by a shared token header | Simpler, but a leaked token signs anything and nothing stops replays. HMAC over timestamp and body is what most platforms send. |
| Retry inside each build | Five copies drift. One client in `gtm_guard` is reused by Builds 4 and 5. |
| Jitter in backoff | Right for real traffic, but it breaks the demo's fixed numbers. Named as a shortcut. |

## Risks and mitigations

- **Retrying a write that did apply.** Writes carry an idempotency key, the same on every attempt (tested).
- **A forged webhook landing.** HMAC check before parsing, constant time; nothing from it is stored.
- **Replay of an old delivery.** Five-minute window on `X-Timestamp`, and the `webhook_events` key.
- **A flood of forged deliveries.** They are counted, not stored, so they cannot grow the DLQ; R5 fires.
- **Secrets in logs.** The audit and the monitor keep no query strings, headers or payloads; tests check that
  an `Authorization` header and an `?api_key=` value appear in neither. DLQ webhook items keep only a hash.
- **A call to the wrong host or path.** GG7 binds each operation to its URL; redirects are refused.
- **Failure modes.** A failed page or bad item never stops the run: it is dead-lettered and alerted on. A
  bad campaigns response, or a guard refusal, stops the demo step (it returns failure).
- **Scale.** The DLQ is one file with one writer (shortcut above); the monitor lives in memory for one run
  and is written to `out/reliability_report.json`; responses are capped at 10 MB and webhook bodies at 1 MB;
  page numbers are assumed contiguous (shortcut above).
- **Data exposure.** Webhooks carry email hashes only, matching the brief. The DLQ holds billing rows (no
  contact data) and webhook body hashes.

## Implementation Plan

### Phases

Each phase ends with ruff, mypy strict and the new tests passing at 100% line and branch coverage of the
changed files. The full suite needs the private engine, which only CI can reach.

1. `gtm_guard`: `client.py`, `webhooks.py` (drafted during review), GG7, `with_retry` Retry-After, DLQ
   content key; `warehouse.load(skip_existing=)`; migration 002. Tests.
2. `builds/03_reliability/reliability.py` and `tests/test_reliability.py`.
3. The demo step, `make reliability`, `tests/test_demo.py`, the build README, the `builds/README.md` line,
   Build 2's comment and README updates.
4. Bandit and Semgrep over the changed code (see Security scans).
5. After the owner's go: the live proof.

### Files

| File | Change |
| --- | --- |
| `packages/gtm_guard/client.py` | New: `Request`, `Response`, `Transport`, `TransientError`, `CallFailed`, `retry_after`, `UrllibTransport`, `Monitor`, `Client` |
| `packages/gtm_guard/webhooks.py` | New: `sign`, `verify` |
| `packages/gtm_guard/__init__.py` | `Policy.targets` and GG7; `with_retry` Retry-After; DLQ content key; the `guarded` shortcut comment points at `Client` |
| `packages/warehouse/__init__.py` | `load(..., skip_existing=False)` |
| `packages/warehouse/migrations/002_webhook_events.sql` | New table |
| `builds/03_reliability/reliability.py` | New: policy, schemas, mocks, `plan`, `pull_billing`, `replay_billing`, `campaigns`, `receive`, `ingest` |
| `builds/03_reliability/README.md` | New: business problem, internal customer, diagram, how to run, why this and not X, metric, what I learned, how this connects to the engine (the house README contract, as in Build 2's README) |
| `builds/02_signal_outbound/outbound.py`, `README.md` | Shortcut comments name the client; README says what still blocks the n8n file |
| `tests/test_client.py`, `tests/test_webhooks.py`, `tests/test_reliability.py` | New |
| `tests/test_gtm_guard.py` | GG7, Retry-After, DLQ content key |
| `tests/test_warehouse.py` | `skip_existing`; `test_real_migrations_create_the_tables` expects `["001_core.sql", "002_webhook_events.sql"]` and `webhook_events` |
| `tests/test_demo.py` | Full demo prints the reliability lines; `--only reliability` alone builds the warehouse first; a tampered answer fails the step |
| `scripts/demo.py` | Step 7 in the docstring; `step_reliability`; `"reliability"` in `--only` choices, `steps` and `needs_db` |
| `pyproject.toml` | `builds/03_reliability` in pytest `pythonpath` and mypy `mypy_path` |
| `Makefile` | `PYTHONPATH` gains `builds/03_reliability`; `reliability` in `.PHONY`; target `reliability: $(PY) scripts/demo.py --out out --only reliability` |
| `builds/README.md` | Build 3's line links its README |

### Interface

```python
# gtm_guard
@dataclass(frozen=True)
class Policy:
    reads: Mapping[str, frozenset[str]]
    writes: Mapping[str, frozenset[str]] = field(default_factory=dict)
    targets: Mapping[str, str] = field(default_factory=dict)   # "system.operation" -> URL prefix

# gtm_guard.client
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

class TransientError(Exception):
    def __init__(self, reason: str, *, status: int = 0, retry_after: float | None = None) -> None: ...

class CallFailed(RuntimeError):
    def __init__(self, system: str, operation: str, status: int, reason: str) -> None: ...
# Raised with: (status, "HTTP <status>") for a permanent status or a 3xx; (last status, "HTTP <status>") or
# (0, "network: <error>") when retries run out; (0, "bad page shape" | "bad campaigns shape") by callers.

class Monitor:
    def record(self, system: str, operation: str, *, attempts: int, outcome: str) -> None: ...
    def count(self, name: str) -> None: ...
    def seam(self, report: Any) -> None: ...          # reads .name and .passed
    def alerts(self, dlq_depth: int) -> list[str]: ...  # e.g. ["R1 dlq_not_empty", ...]
    def report(self, dlq_depth: int) -> dict[str, Any]: ...

class Client:
    def __init__(self, system: str, base_url: str, policy: Policy, *, transport: Transport, audit: AuditSink,
                 monitor: Monitor, approve: Callable[[Action], bool] | None = None, attempts: int = 4,
                 backoff: Backoff = Backoff(), sleep: Callable[[float], None] = time.sleep,
                 timeout: float = 10.0, headers: Mapping[str, str] | None = None) -> None: ...
    def call(self, operation: str, method: str, path: str, *, params: Mapping[str, str] | None = None,
             body: Mapping[str, Any] | None = None) -> Response: ...

# reliability
MONTH = "2026-11-01"
DEMO_WEBHOOK_KEY = b"demo-only-webhook-signing-key"   # a fixed demo value, not a secret
POLICY = guard.Policy(reads={"billing": frozenset({"list_invoices"}), "email": frozenset({"list_campaigns"})},
                      targets={"billing.list_invoices": "https://billing.test/v1/invoices",
                               "email.list_campaigns": "https://email.test/v1/campaigns"})

@dataclass(frozen=True)
class Plan:
    billing_rows: tuple[dict[str, Any], ...]
    pages: int
    billing_failures: Mapping[int, tuple[int | str, ...]]   # page -> responses before the good one
    campaigns: tuple[str, ...]
    email_failures: tuple[int, ...]                          # campaigns responses before the good one
    deliveries: tuple[tuple[dict[str, str], bytes], ...]
    answer_key: Mapping[str, int]

class MockBilling:                       # a Transport: GET /v1/invoices?month=&page=
    def __init__(self, plan: Plan) -> None: ...
class MockEmail:                         # a Transport: GET /v1/campaigns
    def __init__(self, plan: Plan) -> None: ...
# A scripted int is a status (429 carries Retry-After: 3); "timeout" raises TransientError. Unknown paths: 404.

def plan(tables: Mapping[str, Sequence[Mapping[str, Any]]], *, plants: bool = True,
         sent_to: Sequence[str] = ()) -> Plan: ...
def pull_billing(client: Client, conn: sqlite3.Connection, accounts: set[str], plan: Plan,
                 dlq: DeadLetterQueue, monitor: Monitor) -> int: ...        # rows inserted
def replay_billing(client, conn, accounts, dlq, monitor) -> int: ...       # rows inserted
def campaigns(client: Client) -> frozenset[str]: ...
def receive(conn, headers, body, *, secret, now, campaigns, contacts, accounts, dlq, monitor) -> str: ...
def ingest(conn, deliveries, **same_keywords) -> Counter[str]: ...
```

### Demo step

`scripts/demo.py --only reliability` (and `make reliability`), step 7, after `outbound`:

1. Rebuild the warehouse first (the `audit` step always runs before this one, so a second run gives the same
   answers). Read the tables from `out/warehouse.db`. Run Build 2's `build_leads` (the enrichment mock through the
   guard, as in step 6) and take the first 5 leads' contacts as `sent_to`. Build the plan.
2. Delete `out/dlq.json` and start a new DLQ there, a `ListAudit`, a `Monitor`, and the two clients over the
   mocks with a `sleep` that only adds up the simulated wait.
3. Pull billing, replay the DLQ, read campaigns, ingest the deliveries.
4. Re-run: a second pull and a second ingest, with the same DLQ and a second monitor whose report is not
   checked for alerts. The mocks' failure scripts are used up, so the re-run sees no failures.
5. Write `out/reliability_report.json` (the first monitor's report). Print one line each for billing,
   webhooks, the DLQ, alerts, the re-run, the before/after metric, Build 2's loop, and the clean run.
6. Pass only if: the warehouse holds exactly 400 `2026-11-01` billing rows and 65 `wh-` touches; ingest
   outcomes match the answer key; the re-run inserted 0 rows and 0 touches and left the DLQ at 6; the DLQ
   reasons are exactly the planted ones; the alerts are exactly R1-R5; `freshness:month` now passes; Build 2
   picks none of the `sent_to` contacts; and the same flow on a clean warehouse (`connect(":memory:")`,
   `migrate`, load `sample_data.generate(n, plants=False)` tables; `sent_to` from Build 2 on those tables, as in step 1;
   DLQ at `out/dlq-clean.json`) leaves its DLQ
   empty and fires no alert.

The step adds a billing month and touches to `out/warehouse.db`. A later `--only outbound` still gives its
expected answers: the 60 engine-campaign contacts were already inside the 30-day window, and the 5 `sent_to`
contacts only make Build 2 pick another contact or skip the account, which its checks allow. `audit`
rebuilds the warehouse each `make demo`.

### Security scans

Bandit (approved Nov 29, pinned in its own pending PR) and Semgrep (approved) are installed in a throwaway
virtualenv outside the repo, not added to `requirements.txt` here: `bandit -q -r packages scripts builds`
and `semgrep scan --config p/python --error packages builds scripts`. Pass bar: no new finding in the changed
files, or each one fixed or marked `# nosec <ID>` with a reason. SonarQube is a server product that needs its
own host (a Java server and a database) and is not in the approved tool list given to this build; it is
raised with the coordinator as a separate decision for the owner. Semgrep is used at its current release,
recorded in the PR.

### Tests

- Client: the Action matches the request; a refusal sends nothing and records `refused`; each transient
  status and a timeout retries; Retry-After is honoured, and above the cap fails at once; a permanent status
  and a 3xx do not retry; exhausted retries raise `CallFailed`; an unexpected transport error is recorded and
  re-raised; the idempotency key is on writes only and equal across attempts; the monitor and audit hold no
  header, query string or body (checked with an `Authorization` header and `?api_key=`).
- `UrllibTransport` against a local `http.server` thread: 200, an error status, a refused redirect, the size
  cap, a refused `http://` non-local URL and `ftp://` URL, a connection error mapped to `TransientError`.
- The bypass scan.
- GG7: matching target, wrong host, wrong path, path that only shares a prefix, `..`, operation without a
  target, policies without targets unchanged.
- Webhooks: good; missing header; non-digit timestamp; stale either way; bad signature; short secret raises;
  Hypothesis: any change to the body fails verification.
- Reliability: every refusal path of `receive`; duplicate; recorded; bad page shape; every row check;
  replay that lands and replay that fails; the full plant matches the answer key; clean data gives no alert.
- Demo: as in the Files table.

## EGM review summary

Draft 1 was reviewed by eight fresh reviewers (zoom out, inventive catalyst, comprehension, design critic,
structural, style, implementation readiness, codebase details); reports are in
[reviews/03-reliability](reviews/03-reliability/). Blockers fixed in draft 2:

- The re-run would have doubled the DLQ (uuid ids): the DLQ now keys items by content.
- `plant`/`plan` naming, and undefined DLQ reasons and item shapes: one name, every reason listed.
- The "before" numbers did not match the schema: restated with their assumptions (200 / 6 / 3).

Majors fixed: GG7 binds operations to host and path (the live proof's "any other call is refused" was
false); forged deliveries are counted (R5), not stored; Retry-After above the cap fails instead of retrying
early; the 404 "outage" became 503s; `orphan contact` check; empty-secret and body-size guards; clean-run
counts; Build 2's loop is proven, and its shortcut comments updated; demo wiring, paths and scans spelled
out; risks cover failure modes, scale and exposure; alternatives give trade-offs.

Stage 8 (intermediate zoom out) on draft 2 found no Blocker; its fixes are in this draft: forged and
oversized deliveries are both counted, never stored; "lost" covers authenticated records only; the step
rebuilds the warehouse first, so it can be re-run.

Declined: moving `Monitor` out of `gtm_guard` (Build 5 reuses it); a DLQ resolve call and keeping verified
bodies for replay (named as non-goals); refreshing campaigns before replaying refused webhooks (they stay in
the DLQ for a person).
