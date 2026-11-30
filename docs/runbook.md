# Runbook

How to connect a CRM, run an import, keep it in sync on a schedule, read the result and fix what goes wrong.
Everything here is read-only: the connector cannot change the CRM.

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
   Contact and Opportunity, and read access to these fields (plus any your mapping file names, section 3b):
   - Account: Name, Website, Industry, NumberOfEmployees, BillingCountry, OwnerId, SystemModstamp
   - Contact: AccountId, Email, Title, SystemModstamp
   - Opportunity: AccountId, StageName, Amount, CreatedDate, CloseDate, IsClosed, IsWon, SystemModstamp
2. Let GTM Stack sign in as that user (for scheduled syncs; it signs in again on its own when a token expires):
   1. **Setup > App Manager > New Connected App** (newer orgs: **New External Client App**). Name it
      `GTM Stack (read-only)`, tick **Enable OAuth Settings**, use any callback URL (`https://localhost`), and
      add the scope **Manage user data via APIs (api)**.
   2. Tick **Enable Client Credentials Flow**, then **Save**.
   3. **Manage > Edit Policies**: under **Client Credentials Flow**, set **Run As** to the integration user.
   4. **Manage Consumer Details**: copy the **Consumer Key** and **Consumer Secret**. These are
      `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET`. `SALESFORCE_INSTANCE_URL` is the org's
      `https://<org>.my.salesforce.com`.

   For a one-off import you can instead give a ready token: with the
   [Salesforce CLI](https://developer.salesforce.com/tools/salesforcecli), run
   `sf org login web --instance-url https://<org>.my.salesforce.com`, sign in as the integration user, then
   `sf org display --json` and copy `accessToken` as `SALESFORCE_ACCESS_TOKEN`. It expires after a few hours.

Keep tokens in environment variables or a secrets manager, never in a file in the repo or typed on a command
line. A HubSpot service key does not expire, so rotate it on a schedule (section 6).

## 2. Run an import

Get the code (`git clone https://github.com/dontaxbernard/gtm-stack`, or **Code > Download ZIP** on GitHub).
It needs Python 3.11 or newer and nothing else (standard library only). From the repo folder:

```
read -rs HUBSPOT_TOKEN && export HUBSPOT_TOKEN    # paste the token, press Enter (kept out of shell history)
make crm-import PY=python3 CRM=hubspot
```

Without `make` (Windows: set the variables with `set`):
`PYTHONPATH=src python3 -m gtm_stack.cli.crm_import --crm hubspot`

It reads every company, contact and deal, loads a fresh `out/crm/<crm>/warehouse.db` and writes the
scorecard. Cost: about 1,000 API calls per 100,000 HubSpot records (100 a page), or 50 per 100,000 Salesforce
records (2,000 a page), well inside both CRMs' daily limits. HubSpot allows about 10 calls a second, so
100,000 records take a few minutes.

## 2b. Keep it in sync on a schedule

`make crm-sync` keeps `out/crm/<crm>/warehouse.db` between runs. The first run reads everything; later runs
read only what changed since the last good run (about one call per 200 changed HubSpot records); once a day a
full run removes records deleted in the CRM. Rows are written as they arrive, so a large CRM does not need to
fit in memory.

```
make crm-sync PY=python3 CRM=hubspot                              # add MAPPING=crm-mapping.toml (section 3b)
make crm-sync PY=python3 CRM=hubspot SYNC_ARGS="--mode full"      # force a full run
```

Run it every hour from the machine or private CI that holds the token. With cron (`crontab -e`), where
`/etc/gtm-stack.env` holds the `export HUBSPOT_TOKEN=...` line and only its owner can read it (`chmod 600`):

```
0 * * * *  cd /opt/gtm-stack && . /etc/gtm-stack.env && make crm-sync PY=python3 CRM=hubspot >> out/crm-sync.log 2>&1
```

On a Mac, a launchd job does the same; keep the token in Keychain and read it in the job with
`security find-generic-password -s gtm-hubspot -w`. Only one sync per CRM runs at a time: a second one exits 1
with `another sync is running`.

Options (`SYNC_ARGS="..."`): `--mode auto|full|incremental` (default `auto`), `--full-every-hours 24`,
`--max-age-hours 26` (older than this, the last good sync is stale), `--allow-large-delete` (section 4).

Each run writes `status.json` for a monitor: `status` (`ok` or `failed`), `at`, and after a failure
`last_ok_at` and `stale` (true when the last good sync is older than `--max-age-hours`). Alert on `stale`, not
on one failed run: the next run repeats a failed one.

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

`crm-sync`'s scorecard adds `freshness:finished_at`: when the last good sync finished.

The scorecard gives counts, not the records behind them; a list of the affected record ids comes next.

## 3b. Map your own fields (custom properties, Clay, stages, segments)

Without a mapping file GTM Stack reads each CRM's standard fields. A mapping file names your own, including the
properties Clay writes into the CRM. One file can hold both CRMs; property names are the CRM's internal or API
names (HubSpot: **Settings > Properties**, the property's **Internal name**; Salesforce: the field's **API
Name**).

```toml
[hubspot.fields]                    # warehouse field = properties to try, the first non-empty one wins
industry = ["industry", "clay_industry"]
employees = ["numberofemployees", "clay_employee_count"]

[hubspot.stages]                    # an open deal's stage id = the name to keep
appointmentscheduled = "Discovery"

[hubspot.segments]                  # an industry value = a segment, kept as vertical=<name>
COMPUTER_SOFTWARE = "saas"

[salesforce.fields]
loss_reason = ["Loss_Reason__c"]
```

Fields you can map: `name`, `domain`, `industry`, `employees`, `region`, `owner` (accounts); `email`, `role`
(contacts); `stage`, `amount`, `loss_reason` (deals). Up to 5 properties each. A mapping replaces the standard
list for that field, so list the standard property first if it should win. The token needs read access to every
property you name.

## Your data on disk

`out/crm/<crm>/` holds the company's accounts and deals (contact emails only as hashes), on the machine that
ran the import. `crm-import` replaces it each run; `crm-sync` keeps it current. Delete the folder when you are done with it; nothing else keeps a copy.

## 4. When it fails

The command exits 1 and prints one line. It never prints the token or a record's contents.

| Message | Fix |
| --- | --- |
| `no token given` | Set the environment variable for that CRM |
| `token expired or invalid` | Make a new token. With `SALESFORCE_CLIENT_ID` set, Salesforce signs in again on its own; if it still fails, the Connected App's Run As user lost access |
| `salesforce sign-in: the client id or secret was refused, or the client-credentials flow is off` | Check the Consumer Key and Secret, and that **Enable Client Credentials Flow** and **Run As** are set (section 1) |
| `another sync is running` | A run is still going; the scheduler can try again next hour. A lock left by a run that died is taken over after 6 hours |
| `the full pull would remove N of M rows; check the token's access` | A full run would delete more than half of a table. Usually the token lost access; fix that. If the records really were deleted, run once with `SYNC_ARGS="--mode full --allow-large-delete"` |
| `more than 10000 ... changed at the same moment; run a full sync` | A bulk update touched more than 10,000 HubSpot records at once: run with `SYNC_ARGS="--mode full"` |
| `mapping file ...` / `[hubspot.fields] ...` | The mapping file can't be read or a key is wrong; the message names the key |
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
`SALESFORCE_INSTANCE_URL` with either `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET`, or
`SALESFORCE_ACCESS_TOKEN`).

## 6. Rotate a token

Make the new token, replace the secret or environment variable, run an import to confirm, then delete the old
token in the CRM (HubSpot: open the service key, click **Rotate**, then **Rotate and expire later**, which keeps the old key
working for 7 days; or turn on **Automatic rotation** every 3, 6 or 12 months).
