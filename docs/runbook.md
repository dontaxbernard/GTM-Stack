# Runbook

How to connect a CRM, run an import, read the result and fix what goes wrong. Everything here is read-only:
the connector cannot change the CRM.

## 1. Make a read-only token

**HubSpot** (a super admin does this once, about 10 minutes):

1. In HubSpot, open **Settings** (the gear), then **Integrations**, then **Private Apps** (some accounts show
   it as **Legacy Apps**). Click **Create a private app**.
2. Name it `GTM Stack (read-only)`.
3. On **Scopes**, tick only `crm.objects.companies.read`, `crm.objects.contacts.read` and
   `crm.objects.deals.read`. Leave every `write` scope off.
4. Click **Create app**, then **Show token**, and copy it. This is `HUBSPOT_TOKEN`.

**Salesforce** (an admin does this once):

1. Create an integration user whose permission set gives **API Enabled** and **Read** (not Edit) on Account,
   Contact and Opportunity, with field access to the fields in `packages/crm_connectors/salesforce.py`.
2. Get an access token for that user and the org's URL (`https://<org>.my.salesforce.com`). These are
   `SALESFORCE_ACCESS_TOKEN` and `SALESFORCE_INSTANCE_URL`. An access token expires after a few hours until
   automatic token refresh ships.

Keep tokens in environment variables or a secrets manager, never in a file in the repo or on a command line.

## 2. Run an import

Needs Python 3.11 or newer and nothing else (standard library only):

```
export HUBSPOT_TOKEN=...            # or SALESFORCE_INSTANCE_URL and SALESFORCE_ACCESS_TOKEN
make crm-import PY=python3 CRM=hubspot
```

It reads every company, contact and deal (100 a page for HubSpot), loads a fresh `out/crm/<crm>/warehouse.db`
and writes the scorecard. Expect about 1,000 API calls per 100,000 HubSpot records.

## 3. Read the result

`out/crm/<crm>/scorecard.md` opens with one table: per object, records loaded, skipped and returned. Loaded
plus skipped always equals what the CRM returned. Skips are named: `no_id`, `no_email` (contacts are kept only
as an email hash), `no_created_at`, `duplicate_id`.

Then the data-quality checks, each pass or FAIL with its number:

| Check | What a FAIL means | Target |
| --- | --- | --- |
| completeness | Accounts missing domain, name, industry, country, employees or owner | 98% complete |
| duplicate_rate | Accounts that look like the same company | 1% or less |
| null_rate:owner_id | Accounts with no owner | none |
| referential (contacts, deals) | Contacts or deals not linked to a known account | none |
| schema_valid_rate | A field came back with the wrong type | all valid |

A failed check is a finding about the CRM's data, not a failed run: the command still exits 0.

## 4. When it fails

The command exits 1 and prints one line. It never prints the token or a record's contents.

| Message | Fix |
| --- | --- |
| `no token given` | Set the environment variable for that CRM |
| `token expired or invalid` | Make a new token (Salesforce access tokens expire after hours) |
| `token refused` / `the token is missing a read scope` | Add the three read scopes (HubSpot) or Read access (Salesforce) |
| `the CRM's daily API limit is used up` | Wait for the limit to reset, or run off-peak |
| `a field is hidden from this user (field-level security)` | Give the integration user read access to the fields listed in `salesforce.py` |
| `the instance URL must be ...` | Use the bare org URL, `https://<org>.my.salesforce.com` |
| `HTTP 5xx` after retries | The CRM is down; run again later. Rate limits (429) are retried with backoff |
| `reply has no results list` / `next-page cursor repeats` / `got N records, the query matched M` | The CRM's API changed shape or lost a page; open an issue with the message |

## 5. Live check from GitHub Actions (test CRMs only)

`crm-live-check` (Actions tab, **Run workflow**) reads a test CRM with made-up records and puts the
name-checked scorecard on the run page. This repo is public, so never point it at a company's real CRM; run a
real CRM with `make crm-import` on the company's own machine or a private copy.

Setup, once: **Settings > Environments > New environment** named `crm-live`, limit deployment branches to
`main`, add a required reviewer, then add the secrets `HUBSPOT_TOKEN` (and, for Salesforce,
`SALESFORCE_INSTANCE_URL` and `SALESFORCE_ACCESS_TOKEN`).

## 6. Rotate a token

Make the new token, replace the secret or environment variable, run an import to confirm, then delete the old
token in the CRM (HubSpot: the private app's **Rotate** button does both).
