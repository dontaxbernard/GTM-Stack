# CRM connectors: HubSpot and Salesforce, read-only

Status: draft 2 (after review). Every known limit is named in a code comment or listed under Known limits.

## Problem

Every build runs on generated sample data. A company can't use GTM Stack until it reads that company's own CRM.
The first step is reading, never writing: a connector that pulls the CRM into the warehouse so the audit,
dedupe, outbound, copilot and inbound builds run on real records, and that cannot change anything in the CRM.

**Internal customer:** RevOps, connecting the company's CRM once.

## Primary metric

**Import fidelity:** every record the CRM returns ends in exactly one counted outcome (`loaded` or a named
`skipped:<reason>`), and the counts add up to what the CRM returned. Then the Build 1 scorecard runs on the
imported data.

## Goals

1. One connector shape for every CRM: `pull() -> Import` (the warehouse rows plus per-object counts).
2. HubSpot (CRM v3 objects API) and Salesforce (REST query API) adapters, standard library HTTP only, through
   Build 3's `gtm_guard.client.Client` (guard, retry with backoff on 429/5xx, monitor).
3. Read-only by construction: the policy declares reads only, each bound to its URL prefix (GG7). Any write is
   denied (GG3), and a read sent with a writing method is denied (GG4).
4. No contact email is ever stored: it is hashed in the adapter, before the row exists. The token never reaches
   the audit log, the monitor or an error message.
5. A CLI (`make crm-import CRM=hubspot`) loads a fresh warehouse and writes the scorecard for that CRM. It exits
   1 only when the import fails; failed checks are findings on the scorecard. Every line it prints is a fixed
   template plus numbers, so no record text reaches a (public) run log.
6. Tests need no keys and no network: fake transports serve made-up replies in each API's real shape.
7. A manual GitHub Actions run (`crm-live-check`) proves one CRM live: `main` only, in a `crm-live`
   environment holding the secrets, nothing uploaded, scorecard through `summary_gate`. For test CRMs with
   made-up records only, since this repo's run pages are public.

## Non-goals

Writes of any kind. Incremental or scheduled sync, OAuth flows and token refresh, per-company field mapping
files, more than two CRMs (all in the next PRs). Activities, emails, calls and custom objects.

## Design

New package `packages/crm_connectors`: `__init__.py` (shape, mapping helpers, `load`), `hubspot.py`,
`salesforce.py`. New `scripts/crm_import.py`. New workflow `.github/workflows/crm-live-check.yml`.

**Operations** (all GET, all reads; paths below, parameters separate, so Client builds one query string):

| CRM | Operation | Guard target | Parameters | Next page |
| --- | --- | --- | --- | --- |
| hubspot | `list_companies` | `https://api.hubapi.com/crm/v3/objects/companies` | `limit=100`, `properties`, `archived=false` | `paging.next.after` |
| hubspot | `list_contacts` | `…/crm/v3/objects/contacts` | the same + `associations=companies` | the same |
| hubspot | `list_deals` | `…/crm/v3/objects/deals` | the same + `associations=companies` | the same |
| salesforce | `query` | `<instance>/services/data/v61.0/query` | `q=<SOQL>` on page 1 only | `nextRecordsUrl` until `done` |

HubSpot returns only a few default properties, so each list names its own (constants in `hubspot.py`).
Salesforce runs three constant SOQL queries. `nextRecordsUrl` must start with the query path. The instance URL
must be a bare `https` host under `.salesforce.com` or `.force.com` (no path, port or login), since the token
goes wherever it points. A repeating cursor stops the run; `MAX_PAGES` (100,000) is a backstop.

Retries: 6 attempts, backoff from 2 s to 30 s, honouring `Retry-After` (HubSpot's limit is a rolling 10 s window).

**Mapping** (ids prefixed with the CRM, so two CRMs never collide; an empty optional value is `None`):

| Table | Column | HubSpot | Salesforce |
| --- | --- | --- | --- |
| accounts | account_id, source_ids | `hubspot:<id>`, `{"crm": "hubspot:<id>"}` | `salesforce:<Id>`, the same |
| | domain | `domain`, normalized (`""` if none) | host of `Website`, normalized |
| | name | `name` (`""` if none) | `Name` |
| | segment_id | `industry=<industry>`, or `None` | `industry=<Industry>`, or `None` |
| | employees, region | `numberofemployees` (int), `country` | `NumberOfEmployees`, `BillingCountry` |
| | owner_id | `hubspot:owner:<hubspot_owner_id>`, or `None` | `salesforce:owner:<OwnerId>`, or `None` |
| contacts | contact_id | `hubspot:<id>` | `salesforce:<Id>` |
| | account_id | `associatedcompanyid`, else the primary association | `AccountId` (`""` if none) |
| | email_hash, role | `sample_data.email_hash(email)`, `jobtitle` | the same of `Email`, `Title` |
| opportunities | opp_id, account_id | `hubspot:<id>`, primary `deal_to_company` association, else lowest id | `salesforce:<Id>`, `AccountId` |
| | stage | `closed` when closed, else `dealstage` | `closed` when closed, else `StageName` |
| | amount | `amount`, whole number | `Amount`, whole number |
| | created_at | `createdate`, ISO-8601 UTC | `CreatedDate` |
| | closed_at | `closedate`, only when closed | `CloseDate`, only when closed |
| | outcome | `won` / `lost` / `None` from `hs_is_closed_won`, `hs_is_closed` | from `IsWon`, `IsClosed` |
| | loss_reason | `closed_lost_reason`, when lost | none (no standard field) |

`segments` gets one row per industry (`name`, `rules={"industry": …}`, `version=1`), loaded before accounts.
An empty `account_id` on a contact or deal is kept so the referential check counts it. Skipped and counted:
`no_id`, `no_email` (missing or no `@`), `no_created_at`, `duplicate_id`. Salesforce's `totalSize` must equal
the records received, so a lost page fails the run.

**Errors** name the CRM, object and page, never the token or a record: 401 or `INVALID_SESSION_ID` is "token
expired or invalid"; HubSpot `MISSING_SCOPES`, Salesforce `REQUEST_LIMIT_EXCEEDED`, `INVALID_FIELD` and
`INVALID_TYPE` each get a fixed message (the reply is read for its code only); other 403 is "token refused".

**Scorecard on real data:** Build 1's completeness, duplicate rates, row count, schema (optional fields may be
`None`), owner null rate, and contact and deal referential checks. Signal and billing freshness are left out.
Output goes to `out/crm/<crm>/` (gitignored).

**Read-only, twice:** the policy declares reads only, and the runbook asks for a token that can only read
(HubSpot: three `.read` scopes; Salesforce: a read-only integration user).

**Forward compatibility:** PR 2's incremental HubSpot sync uses the search API, a POST. It will add a
read declared for POST to exact `/search` paths only, rather than loosening GG4 for every read.

## Known limits

Updated by [07 CRM sync](07-crm-sync.md): incremental and scheduled sync, Salesforce client-credentials sign-in
with renewal, streaming upserts, and the mapping file (stages, segments, custom and Clay-filled fields) have
shipped, so the limits below that named them are closed. The rest stand.

- Full pull every run; incremental sync comes next.
- Salesforce takes a ready access token (`SALESFORCE_ACCESS_TOKEN` + `SALESFORCE_INSTANCE_URL`); the OAuth
  client-credentials flow with refresh comes with the sync PR.
- HubSpot's list API returns up to 100 associations per record; only the first company is used.
- Industry values become `industry=` segments as-is, so they don't join the engine's `vertical=` segments; the
  mapping file comes next. HubSpot industries are codes, Salesforce's are labels; country is free text.
- Builds 2 to 5 still run on the sample warehouse; pointing them at the import comes with the sync PR.
- The whole pull is held in memory (about 1 KB a record); streaming per page comes with the sync PR.
- Salesforce fields hidden by field-level security fail the query with a named error; a describe call that
  drops hidden fields comes with the mapping PR.
- `email_hash` is unsalted SHA-256, so it is pseudonymous, not anonymous; treat `out/crm/` as personal data.
- Amounts are stored in each deal's own currency.
- HubSpot open-deal stages are pipeline stage ids (`appointmentscheduled`, or numbers in custom pipelines);
  the mapping file will name them.
- A Salesforce access token expires within hours, so the Salesforce live check works soon after a token is
  made, until token refresh ships.
- Dedupe knows the common two-label public suffixes (`co.uk`, `com.au`, ...), not the full Public Suffix List,
  and never groups webmail domains.
