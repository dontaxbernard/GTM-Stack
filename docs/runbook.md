# Runbook

How to connect a CRM, run an import, read the result and fix what goes wrong. Everything here is read-only:
the connector cannot change the CRM.

## 1. Make a read-only token

**HubSpot** (a super admin does this once, about 10 minutes):

HubSpot calls this a **service key**. A super admin, or a user with **Developer tools access**, does this
once, in about 5 minutes:

1. In HubSpot's left menu, open **Development**, then **Keys**, then **Service keys** (some accounts show it
   under **Settings > Integrations > Service Keys**). Click **Create service key**.
2. Name it `GTM Stack (read-only)`.
3. Click **Add new scope**. Use **Find a scope** to tick only `crm.objects.companies.read`,
   `crm.objects.contacts.read` and `crm.objects.deals.read`, then click **Update**. Leave every `write` scope
   off.
4. Click **Create**, then confirm.
5. Open the key's name, click **Show**, then **Copy**. This is `HUBSPOT_TOKEN`.

Accounts that still offer **Private Apps** can use a private app with the same three scopes instead; its
access token works the same way.

**Salesforce** (an admin does this once; sandboxes work the same way):

1. Create an integration user whose permission set gives **API Enabled** and **Read** (not Edit) on Account,
   Contact and Opportunity, and read access to these fields:
   - Account: Name, Website, Industry, NumberOfEmployees, BillingCountry, OwnerId
   - Contact: AccountId, Email, Title
   - Opportunity: AccountId, StageName, Amount, CreatedDate, CloseDate, IsClosed, IsWon
2. Get an access token for that user. One way, with Salesforce's own command-line tool
   ([Salesforce CLI](https://developer.salesforce.com/tools/salesforcecli)): run
   `sf org login web --instance-url https://<org>.my.salesforce.com`, sign in as the integration user, then
   `sf org display --json` and copy `accessToken` and `instanceUrl`. These are `SALESFORCE_ACCESS_TOKEN` and
   `SALESFORCE_INSTANCE_URL`. The token expires after a few hours, so run the import soon after; automatic
   token refresh comes with the sync release.

Keep tokens in environment variables or a secrets manager, never in a file in the repo or typed on a command
line. A HubSpot service key does not expire, so rotate it on a schedule (section 6).

## 2. Run an import

Get the code (`git clone https://github.com/dontaxbernard/gtm-stack`, or **Code > Download ZIP** on GitHub).
It needs Python 3.11 or newer and nothing else (standard library only). From the repo folder:

```
read -rs HUBSPOT_TOKEN && export HUBSPOT_TOKEN    # paste the token, press Enter (kept out of shell history)
make crm-import PY=python3 CRM=hubspot
```

Without `make` (Windows: set the variables with `set`, and use `;` instead of `:` in `PYTHONPATH`):
`PYTHONPATH=packages:scripts:builds/01_revenue_data python3 scripts/crm_import.py --crm hubspot`

It reads every company, contact and deal, loads a fresh `out/crm/<crm>/warehouse.db` and writes the
scorecard. Cost: about 1,000 API calls per 100,000 HubSpot records (100 a page), or 50 per 100,000 Salesforce
records (2,000 a page), well inside both CRMs' daily limits. HubSpot allows about 10 calls a second, so
100,000 records take a few minutes.

## 3. Read the result

`out/crm/<crm>/scorecard.md` opens with one table: per object, records loaded, skipped and returned. Loaded
plus skipped always equals what the CRM returned. Skips are named: `no_id`, `no_email` (contacts are kept only
as an email hash), `no_created_at`, `duplicate_id`.

Then the data-quality checks, each pass or FAIL with its number. The targets are GTM Stack's own bar for data
the other builds can trust, not a comparison with other companies; most CRMs miss some on a first import. A
failed check is a finding about the CRM's data, not a failed run: the command still exits 0.

| Check | Reads (HubSpot / Salesforce) | What a FAIL means, and what to do | Target |
| --- | --- | --- | --- |
| completeness | domain, name, industry, number of employees, country, owner / Website, Name, Industry, NumberOfEmployees, BillingCountry, OwnerId | Accounts missing one of these. Fill them, or enrich them in bulk | 98% complete |
| duplicate_rate | the company domain | Two or more accounts on one registrable domain (`eu.acme.co.uk` and `acme.co.uk`). Same name: merge. Different name: may be a parent and child, so review. Webmail domains never count | 1% or less |
| duplicate_rate:if_safe_merges_applied | the same | The rate left after merging only the same-name pairs | 1% or less |
| null_rate:owner_id | owner / OwnerId | Accounts with no owner, so no rep works them. Assign owners | none |
| referential (contacts, deals) | primary company / AccountId | Contacts or deals linked to no account. Link them | none |
| schema_valid_rate | every account field | A field came back in an unexpected type | all valid |
| row_count | | No accounts came back: check the token's access | 1 or more |

The scorecard gives counts, not the records behind them; a list of the affected record ids comes next.

## Your data on disk

`out/crm/<crm>/` holds the company's accounts and deals (contact emails only as hashes), on the machine that
ran the import. Each run replaces it. Delete the folder when you are done with it; nothing else keeps a copy.

## 4. When it fails

The command exits 1 and prints one line. It never prints the token or a record's contents.

| Message | Fix |
| --- | --- |
| `no token given` | Set the environment variable for that CRM |
| `token expired or invalid` | Make a new token (Salesforce access tokens expire after a few hours, so a long import can stop partway; run it again) |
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
`main`, tick **Required reviewers** and add yourself, then add the secrets `HUBSPOT_TOKEN` (and, for Salesforce,
`SALESFORCE_INSTANCE_URL` and `SALESFORCE_ACCESS_TOKEN`).

## 6. Rotate a token

Make the new token, replace the secret or environment variable, run an import to confirm, then delete the old
token in the CRM (HubSpot: open the service key, click **Rotate**, then **Rotate and expire later**, which keeps the old key
working for 7 days; or turn on **Automatic rotation** every 3, 6 or 12 months).
