# Runbook

How to connect a CRM, run an import, keep it in sync on a schedule, read the result and fix what goes wrong.
Imports and syncs are read-only. CRM write-back (section 3d), the CRM cleanup (section 3e) and
sending email (section 3b) each wait for a typed yes.

## 1. Make a read-only token

**HubSpot.** HubSpot calls this a **service key**. A super admin, or a user with **Developer tools access**, does this
once, in about 5 minutes:

1. In HubSpot's left menu, open **Development**, then **Keys**, then **Service keys** (some accounts show it
   under **Settings > Integrations > Service Keys**). Click **Create service key**.
2. Name it `GTM Stack (read-only)`.
3. Click **Add new scope**. Use **Find a scope** to tick only `crm.objects.companies.read`,
   `crm.objects.contacts.read` and `crm.objects.deals.read`, then click **Update**. Leave every `write` scope
   off. To route website sign-ups from HubSpot Forms (section 3c), also tick `forms`, which reads form
   submissions. A key made earlier can take it later: open the key, **Add new scope**, tick `forms`, **Update**.
4. Click **Create**, then confirm.
5. Open the key's name, click **Show**, then **Copy**. This is `HUBSPOT_TOKEN`.

Accounts that still offer **Private Apps** can use a private app with the same scopes instead; its
access token works the same way.

**Salesforce** (an admin does this once; sandboxes work the same way):

1. Create an integration user: user licence **Salesforce Integration** (free, API only) with the profile
   **Minimum Access - API Only Integrations**, and a permission set that gives **API Enabled** and **Read** (not
   Edit) on Account, Contact, Opportunity and Lead, and read access to these fields (plus any your mapping file names,
   section 3b). Read-only depends on this user's permissions, so give it nothing else:
   - Account: Name, Website, Industry, NumberOfEmployees, BillingCountry, OwnerId, LastActivityDate, SystemModstamp
   - Contact: AccountId, Email, HasOptedOutOfEmail (for sending email), Title, SystemModstamp. For the missed revenue
     list, also DoNotCall, Phone and MobilePhone
   - Opportunity: AccountId, StageName, Amount, CreatedDate, CloseDate, IsClosed, IsWon, OwnerId, LastActivityDate,
     HasOpenActivity, HasOverdueTask, SystemModstamp
   - Lead: Company, Title, Email, Phone, MobilePhone, Status, OwnerId, IsConverted, DoNotCall, HasOptedOutOfEmail,
     LastActivityDate, CreatedDate, SystemModstamp. Used for the [missed revenue list](missed-revenue.md) and the monthly
     cleanup (section 3e). Without them the import works and says that leads were not read

   **A new Salesforce org hides DoNotCall and HasOptedOutOfEmail from everyone, admins too**, so give Read on both, for
   Contact and Lead. A field the user may not see is left out, and the import names it. While either of the two is hidden, a lead
   counts as having asked to be left alone, and the cleanup merges no contacts or no leads. After you allow more, sync with
   `SYNC_ARGS="--mode full"`: a quick sync reads only what changed.
2. Let GTM Stack sign in as that user (for scheduled syncs; it signs in again on its own when a token expires):
   1. **Setup**, search **External Client App Manager**, click **New External Client App**. Name it
      `GTM Stack (read-only)`, Distribution State **Local**.
   2. Under **API (Enable OAuth Settings)**, tick **Enable OAuth**, use any callback URL (`https://localhost`),
      add the scope **Manage user data via APIs (api)**, and under **Flow Enablement** tick **Enable Client
      Credentials Flow**. **Create**.
   3. Open the app's **Policies** tab, **Edit**. Under **OAuth Policies**, tick **Enable Client Credentials
      Flow** and set **Run As** to the integration user. **Save**.
   4. Open the **Settings** tab, **OAuth Settings**, **Consumer Key and Secret** (Salesforce emails you a code
      first). Copy both: they are `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET`.
      `SALESFORCE_INSTANCE_URL` is the org's My Domain URL, `https://<org>.my.salesforce.com`.

   Changes can take up to 10 minutes to apply, so a first try that says the client id or secret was refused may
   only need a wait. Orgs that still allow **App Manager > New Connected App** can use one with the same scope,
   client-credentials flow and Run As user (**Manage > Edit Policies**, **Manage Consumer Details**).

   For a one-off import you can instead give a ready token: with the
   [Salesforce CLI](https://developer.salesforce.com/tools/salesforcecli), run
   `sf org login web --instance-url https://<org>.my.salesforce.com`, sign in as the integration user, then
   `sf org display --json` and copy `accessToken` as `SALESFORCE_ACCESS_TOKEN`. It expires after a few hours.

Keep tokens in environment variables or a secrets manager, never in a file in the repo or typed on a command
line. A HubSpot service key does not expire, so rotate it on a schedule (section 6).

## 2. Run an import

It runs on a Mac or Linux machine (not Windows) with Python 3.11 or newer, git and make. Get the code
(`git clone https://github.com/dontaxbernard/gtm-stack`), then from the repo folder, set up once:

```
make setup-crm
```

If it says GTM Stack needs Python 3.11 or newer, get Python 3.13 (below for a Mac) and run
`make setup-crm PYTHON=python3.13`. Next, run this, paste the token and press Enter. Nothing shows as you paste, and
the token stays out of your shell history:

```
read -rs HUBSPOT_TOKEN && export HUBSPOT_TOKEN
```

Then import:

```
make crm-import CRM=hubspot
```

For Salesforce, set its variables from section 1 the same way, then `make crm-import CRM=salesforce`.

It reads every company, contact and deal, loads a fresh `out/crm/<crm>/warehouse.db` and writes the
scorecard and two review lists (section 3). Cost: about 1,000 API calls per 100,000 HubSpot records (100 a page), or 50 per 100,000 Salesforce
records (2,000 a page), well inside both CRMs' daily limits. HubSpot allows about 10 calls a second, so
100,000 records take a few minutes.

### Get Python, git and make on a Mac

A Mac's own `python3` is usually 3.9, which is too old. Check yours with `python3 --version`.

1. For git and make, run `xcode-select --install` and follow the window it opens. If it says they are already
   installed, go on.
2. Get Python 3.13, either way:
   - With [Homebrew](https://brew.sh): `brew install python@3.13`.
   - Without it: open [Python releases for macOS](https://www.python.org/downloads/macos/), find the newest 3.13 release
     that has a macOS installer, and run it. Then open the Python 3.13 folder in Applications and double-click
     `Install Certificates.command`, or connections to your CRM fail.
3. Open a new terminal window and run `python3.13 --version`. It should answer `Python 3.13` and a number.
4. In the repo folder, run `make setup-crm PYTHON=python3.13` (or `make setup PYTHON=python3.13` for everything).
   Only `make setup` and `make setup-crm` need `PYTHON=`, each time you run them.

Your Mac's own Python stays as it is.

### More than one business on one machine

Give each its own folder, or the second import replaces the first one's data. Use the same folder in every command
for that business, and enter that business's token first:

```
make crm-import CRM=hubspot IMPORT_ARGS="--out out/acme"
make crm-sync CRM=hubspot SYNC_ARGS="--out out/acme"
make data ARGS="--out out/acme backup"
```

`erase`, `restore` and `offboard` take `--out` the same way (sections 8 to 10).

## 2b. Keep it in sync on a schedule

`make crm-sync` keeps `out/crm/<crm>/warehouse.db` between runs. The first run reads everything; later runs
read only what changed since the last good run (HubSpot: two calls per 200 changed contacts or deals, one per
200 companies; search allows about 5 calls a second); once a day a full run marks records deleted in the CRM (`deleted_in_crm_at`; nothing is removed, and a record
that comes back is unmarked). Each full run first copies the warehouse to `warehouse.db.bak`; to go back, stop
the schedule and run `cp out/crm/hubspot/warehouse.db.bak out/crm/hubspot/warehouse.db`.
Rows are written as they arrive, every 5,000, so memory grows only with the number of records (about 100 bytes
each), not their contents. Once a CRM is synced, don't run `crm-import` into the same folder: it refuses, because
it would replace the run history and approved merges.

```
make crm-sync CRM=hubspot
```

Add `MAPPING=crm-mapping.toml` to read your own fields (section 3b), or `SYNC_ARGS="--mode full"` to force a full run.

Run it every hour from the machine or private CI that holds the token, after `make setup-crm` there.

**Linux, cron** (`crontab -e`), where `/etc/gtm-stack.env` holds the `export HUBSPOT_TOKEN=...` line and only its
owner can read it (`chmod 600`):

```cron
0 * * * *  cd /opt/gtm-stack && . /etc/gtm-stack.env && make crm-sync CRM=hubspot >> out/crm-sync.log 2>&1
```

Rotate `out/crm-sync.log` with logrotate (each run adds about 15 lines).

**Mac, launchd.** Put the key in Keychain once (`security add-generic-password -s gtm-hubspot -a "$USER" -w`,
then paste it), then save this as `~/Library/LaunchAgents/com.gtm-stack.crm-sync.plist`, changing the two paths:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.gtm-stack.crm-sync</string>
  <key>WorkingDirectory</key><string>/Users/you/gtm-stack</string>
  <key>ProgramArguments</key><array>
    <string>/bin/zsh</string><string>-c</string>
    <string>export HUBSPOT_TOKEN="$(security find-generic-password -s gtm-hubspot -w)" &amp;&amp; make crm-sync CRM=hubspot</string>
  </array>
  <key>StartCalendarInterval</key><dict><key>Minute</key><integer>0</integer></dict>
  <key>StandardOutPath</key><string>/Users/you/gtm-stack/out/crm-sync.log</string>
  <key>StandardErrorPath</key><string>/Users/you/gtm-stack/out/crm-sync.log</string>
</dict></plist>
```

Load it with `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.gtm-stack.crm-sync.plist`. A
LaunchAgent can read the Keychain only while you are logged in.

Only one run per CRM at a time: a second one exits 1 with `another run is using this warehouse`. The lock is
released when a run exits or dies, so a crash never blocks the next hour.

Options (`SYNC_ARGS="..."`): `--mode auto|full|incremental` (default `auto`), `--full-every-hours 24`,
`--max-age-hours 3` (about twice your schedule), `--allow-large-delete` (section 4). Changing the mapping file
makes the next run full on its own.

**Catch new problems.** `make crm-watch CRM=hubspot` after the sync lists what is new since the last check: duplicates,
missing details and values that look wrong ([crm-watch.md](crm-watch.md)).

**Monitor it.** Every run writes `out/crm/<crm>/status.json`:

| Key | Meaning |
| --- | --- |
| `status`, `at` | `ok` or `failed`, and when this run ended |
| `last_ok_at`, `stale` | When the last good sync ended; `stale` is true when that is older than `--max-age-hours`, or there is none |
| `mode`, `checks_met`, `checks`, `silent_properties` | After a good run: full or incremental, the scorecard, and mapped properties that gave no value |
| `last_full_ok_at`, `deletes_stale` | After a good run: when the last good full run ended; `deletes_stale` is true after two cycles without one, so deleted records are still showing |
| `detail` | After a failed run: the one-line reason (section 4) |

Alert on `stale` or `deletes_stale`, and on `at` going older than two hours, which means runs stopped (machine off, scheduler
removed). One failed run is not worth a page: the next run repeats it. A check to run from any scheduler or
monitor, which exits 1 when either is true:

```
.venv/bin/python -c 'import json,sys,datetime as d; s=json.load(open("out/crm/hubspot/status.json")); at=d.datetime.fromisoformat(s["at"].replace("Z","+00:00")); sys.exit(s["stale"] or s.get("deletes_stale", False) or d.datetime.now(d.UTC)-at>d.timedelta(hours=2))'
```

To have the check for new problems made too, on a day you choose and with a summary by email, use
[the regular check](regular-check.md) instead. It keeps its own key and its own timer.

## 2c. Import CSV files

For a business with no CRM connection, or a lead list from anywhere. It needs `make setup-crm` once (section 2), no
token, and sends nothing anywhere:

```
make csv-import FILES="companies.csv contacts.csv deals.csv"
```

Or one mixed list, into one business's folder:

```
make csv-import FILES=~/Downloads/leads.csv IMPORT_ARGS="--out out/acme"
```

Or every `.csv` in a folder:

```
make csv-import FILES=drop/
```

It writes the same files as `crm-import`, to `out/crm/csv/`. Each run replaces the last, so name every file you want
together. The exception: while people in the last run's files are part way through being emailed, noted or called, those
files are read again too, or the import stops and names them ([by-hand.md](by-hand.md#each-day)). For a file name with spaces, put it in a folder and name the folder.

**What it takes.** The header decides what a file holds; the first lines printed say how each file was read, so check
them. Column order, extra columns, `;` or tab separators and a title above the header are fine.

| A file with | Is read as |
| --- | --- |
| Only company columns (company name, website, industry, size, country, owner) | Companies, one per row, so duplicates are found |
| An email, a person's name, a job title or a contact id | People, each linked to a company |
| A deal or opportunity name or id, or a stage with an amount or close date | Deals, each linked to a company |

One row can hold all three. **To check a company list for duplicates, take out its Email column first:** with one, its
rows are read as people, and rows with one company name are joined, not proposed as duplicates. A person or deal is linked by company id, then website, then company name, then the
email's domain (never webmail). Two names on one domain stay two companies, proposed as `check first`. If no
companies file lists the company, one is made from the row, and with no website it
takes the contact's work email domain. A row that fits two
different companies is left unlinked, in `records_to_fix.csv`.

**Getting the files.** Export with ids: they are what links the files.

- **HubSpot:** on Companies, Contacts and Deals, **Export**, CSV, with all properties and associations. Unzip it if it
  arrives zipped.
- **Salesforce:** a report exported as **Details Only**, CSV, UTF-8, with the Account ID column in each; or Data Loader.
- **Clay:** the table's **Export**, CSV.
- **Excel or Google Sheets:** save as **CSV UTF-8**. Don't open and re-save a CRM's export in Excel: it rounds long ids.

**What to know.**

- A record with no id gets one from its file and row (`csv:leads-row-12` is row 12 of `leads.csv`).
- A person with no email is left out (contacts are kept only as an email hash), as is a repeat of one address in rows
  with no id. Each is counted.
- `Closed Won`, `Won`, `Closed Lost` and `Lost` end a deal; any other stage is open, and the run says how many
  of those the file calls closed. Name yours under `[csv.stages]`.
- An email cell must hold a clear address. With words beside it (`ana ruiz@birch.example` could be two people), two dots
  in a row, two addresses run together or no `.com` part, that person is left out, and the row is named. `Ana <ana@birch.example>`, a list and a
  note in brackets are fine.
- A company id that no companies file lists, on people at different domains, links no one: each goes to the listed company
  their own address names, or is left unlinked in `records_to_fix.csv`. With no companies file they stay together, and
  the run says how many ids are like that.
- A signal can carry the page it came from, in a Source or Source URL column. It counts only when that page is on the
  company's own website; see "Signals and their source" in section 3b.
- A machine's address (`no-reply@`, `postmaster@`) and one that only fills the box (`none@none.example`) are left out and
  counted.
- A size band (`51-200`) counts as its lower end. A value that can't be read is left empty and counted.
- Dates like `03/04/2026` are read month or day first by what the file's other dates show. If they don't show
  it, the run stops and asks for `IMPORT_ARGS="--dates mdy"` or `dmy`.
- For the [missed revenue list](missed-revenue.md), include Last Activity Date or Last Contacted, Create Date, Lead
  Status, and Do Not Call (or Do Not Contact, DNC) and Unsubscribed (or Email Opt Out). When a contacts file's dates could be month or day first, the import goes on and those dates count as
  unreadable: add `--dates`.
- To email the people in the files, see [email.md](email.md) ("Leads from a CSV file").
- The CSV files themselves hold names and addresses. Delete them when you are done; `erase` and `offboard` don't.

**Columns with other names.** Rename the header, or name it in a mapping file (`IMPORT_ARGS="--mapping
crm-mapping.toml"`). Fields are those in section 3b, plus `record_id`, `company_id`, `created_at`, `closed_at`,
`is_closed`, `is_won`, `last_activity`, `next_activity`, `deal_owner`, `currency`, `lead_status`, `lifecycle`,
`deal_count`, `converted`, `do_not_call` and `email_opt_out`:

```toml
[csv.fields]
name = ["Firm"]
email = ["Best Email"]

[csv.stages]
Signed = "Closed Won"
```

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
| referential:contacts, referential:opportunities (deals) | primary company / AccountId | Contacts or deals linked to no account. Link them | none |
| schema_valid_rate | every account field | A field came back in an unexpected type | all valid |
| row_count | | No accounts came back: check the token's access | 1 or more |

Two lists beside the scorecard name the records behind it. Both open in Excel, Numbers or Google Sheets, and each
import or sync writes them again, so save a copy before you fill one in.

| File | One row per | Use it to |
| --- | --- | --- |
| `proposed_merges.csv` | Pair of company records that look like one | Write yes or no in `decision`, then merge the approved pairs in the CRM. `suggestion` is `merge` (same name, and the same domain or a subdomain of it) or `check first` (`why` says what differs). The `keep_` columns describe the record to keep, the `merge_` columns the one to fold into it |
| `records_to_fix.csv` | Company, contact or deal with something missing or probably wrong | Fix it in the CRM, or leave it if it is right, starting at the top: companies with the most deals, then contacts, come first. Contacts and deals show only their record id |

What `records_to_fix.csv` calls probably wrong (nothing is changed or held for it):

- **Company:** a headcount below zero or over 5 million, a web address as its name, or a test record by its name
  (`Test Company 3`, `DO NOT USE`) or website.
- **Contact:** the same address as another contact, an address on another listed company's website domain, or one a
  letter or two from its own company's. The last two are checked by an import, not by a scheduled sync.
- **Deal:** an amount below zero or over 500 times the middle deal's, won with no amount or no close date, won and lost at
  once, closed before it was created, dated before 1990 or in the future, open for over 3 years, or the same company,
  amount, stage and create date as another.

The record to keep is the one with the most linked contacts and deals, then the most filled fields, then the one whose
name isn't all in capitals or all in small letters; a record with a domain is kept over one without. It is a suggestion: contacts with no email are not read, so they are not in these
counts (the scorecard shows how many were skipped). Swap the two if the other record is the better one.

The CRM's own record id is the part after `hubspot:` or `salesforce:`. A merge can't be undone in either.
This list only suggests; section 3e merges, after a named person confirms. Duplicate contacts and deals are not looked for.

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

Fields you can map: `name`, `domain`, `industry`, `employees`, `region`, `owner` and the signal dates below
(accounts); `email`, `role`, `verified_at` (contacts); `stage`, `amount`, `loss_reason` (deals). For the
[missed revenue list](missed-revenue.md): `company_activity` (accounts); `deal_owner`, `deal_activity`, `deal_next`,
`currency` (deals); `lead_owner`, `lead_activity`, `lead_next`, `lead_status`, `lead_phone`, `do_not_call` (leads, and
in Salesforce contacts too). HubSpot has no standard do-not-call property, so name yours: a yes in any of those you list
counts. Up to 5 properties each. A mapping replaces the standard
list for that field, so list the standard property first if it should win. The token needs read access to every
property you name. The first non-empty value wins, so a Clay text value such as `51-200` in a number field wins
over an empty standard field and then reads as no number.

- **Stages:** keys are HubSpot's internal stage ids (**Settings > Objects > Deals > Pipelines**, edit a stage to
  see its internal id; custom pipelines use numbers, so quote them: `"1234567" = "Discovery"`), or Salesforce's
  StageName **API name**.
- **Typos:** HubSpot quietly leaves out a property it doesn't know, so a misspelled name reads as empty. The sync
  prints `mapping: <field> property <name> gave no value in any record` and lists it in `status.json`; check the
  name, or that the property has values yet. Salesforce fails the run instead (`a field is misspelled or hidden`).
- **After a change** the next sync runs full, so every row is read under the new mapping.

### Outbound on your CRM

Outbound needs two things no CRM has as a standard field, so it refuses to run until the mapping names them.
The names below are placeholders: use the internal names of your own properties (HubSpot: **Settings >
Properties**, the property's **Internal name**; Salesforce: the field's **API Name**, often ending in `__c`).

```toml
[hubspot.fields]
funding_at = ["your_funding_date_property"]   # a date: when the company last raised
hiring_at = ["your_hiring_date_property"]     # likewise usage_at, onchain_at
verified_at = ["your_email_verified_property"]  # on contacts: when the email was last verified
```

**Signals and their source.** Two companies can share a name, so a signal can be about the wrong one. Name the field that
links to where each signal was read, and a signal counts only when every link in it is on the company's own website. For
any other page, such as a news site or LinkedIn, open it; if it is about this company, type the page's site
(`news.example`) in the confirming field. A CSV file's `Source URL` and `Confirmed Source Domain` columns are read
without a mapping. The run counts the signals it left out and names the first companies. With no source, or one that is
no link, a signal counts unchecked.

```toml
signal_source = ["your_signal_link_property"]
signal_confirmed = ["your_checked_site_property"]
```

Each signal field gives an account one signal of that kind, seen on that date; after 90 days it no longer counts.
A value that isn't a `YYYY-MM-DD` date (or date and time), or is in the future, is skipped and counted. Then:

1. Turn on an enrichment provider: `make integrations ARGS="--tenant acme connect apollo ..."`, then `test` and
   `enable` (`acme` is your business id, the same one in every command)
   ([integrations.md](integrations.md)).
2. Sync with the mapping: `make crm-sync CRM=hubspot MAPPING=crm-mapping.toml`. Check the line
   `signals: N loaded`; a mapped property that gave nothing is named under `mapping:`.
3. Plan the leads. This uses cached enrichment answers only, at no cost:

```sh
make outbound-run CRM=hubspot ARGS="--tenant acme"
```

This also looks up companies not yet cached, which your enrichment provider charges for:

```sh
make outbound-run CRM=hubspot ARGS="--tenant acme --paid-lookups"
```

The first run without `--paid-lookups` usually finds no leads, because nothing is cached yet. Paid lookups go only
to companies that would become a lead if they fit, and none is made when the run is refused.

It writes `out/outbound/<crm>/runs/<time>/plan.json` (one per run, so past plans stay) and the same file as
`out/outbound/<crm>/plan.json` for the latest run: for each lead the account and contact ids, owner, score, the signal and
its date, and the three-email sequence; account ids are the CRM's own record ids, so a rep can open each one.
Nothing is enrolled, sent or written to the CRM. It refuses a sync older than 24 hours, and refuses the whole list
when a chosen contact has no verified date in 180 days, because one stale address can hurt the sending domain for
every list. `ARGS="--tenant acme --paid-lookups --allow-stale"` lets those contacts through, each named as a warning.

4. Send the first emails, once your email account is connected ([email.md](email.md)). At a terminal, it shows each
   email in full and sends exactly those after you type `yes <number>`. Start with one account:

```sh
make outbound-send TENANT=acme CRM=hubspot ARGS="--only hubspot:123"
```

## 3c. Route your website sign-ups (inbound)

`make inbound-run` reads the sign-ups from your form tools, matches each to its account in the synced CRM, and
proposes a rep, a free slot and a call brief. It needs a good sync from the last 24 hours, and works the same with
`CRM=salesforce`. More than one form tool can feed the same run.

- **HubSpot Forms:** the HubSpot key needs the `forms` scope (section 1; without it the run stops with `the token
  is missing a read scope`). Each form's id is the long code in its URL (**Marketing > Forms**, open the form).
  Name each form with `--form`. Its email field is `email` and its message field is `message` unless you say
  otherwise with `--email-field` and `--message-field`. Sign-ups from the last 7 days are read (`--days`).
- **Any other form tool** (Typeform, Webflow, Google Forms, Jotform): download its responses as CSV and name the
  file with `--csv`, and its columns with `--time-column`, `--email-column`, `--message-column` and, if it has
  one, `--id-column` (without one, a row's id is a hash of the row). Times are ISO-8601 unless you give
  `--time-format` (Google Forms: `'%m/%d/%Y %H:%M:%S'`); a time with no zone is in `--time-zone` (default UTC).
  A hidden spam-trap field, if the form has one, is `--honeypot-column`.

```sh
make inbound-run CRM=hubspot ARGS="--form 0a1b2c3d-1111-2222-3333-444455556666 --sdr hubspot-owner-77"
make inbound-run CRM=hubspot ARGS="--csv responses.csv --sdr hubspot-owner-77 --time-column Timestamp \
  --time-format '%m/%d/%Y %H:%M:%S' --time-zone America/Los_Angeles --email-column Email --message-column Message"
```

A sign-up from a company with an owner in the CRM goes to that owner. Any other goes to one of the reps you name
with `--sdr` (at least one; repeat it for each rep, so a sign-up never lands with an executive or a former
employee who still owns records). Reps are named the way the calendar settings name them: the CRM
owner id with `:` replaced by `-`. A HubSpot owner's id is in **Settings > Users & Teams** (open the user; the
number in the URL), so owner 77 is `hubspot-owner-77`, and the calendar connection's setting is
`reps=hubspot-owner-77=ana@example.com` (that rep's calendar address; [calendar.md](calendar.md)). With no calendar
connected, reps book by hand.

Each run writes `out/inbound/<crm>/runs/<time>/`: `plan.json` (who, which topic, rep and slot, timings; no email
or message), `packets.json` (each rep's call brief: who signed up, by email address, and what your CRM knows) and `audit.json`. `plan.json` and
`packets.json` in `out/inbound/<crm>/` are the latest run's. `held.jsonl` is there when sign-ups were held back as low
interest, by email address: read their messages in the form tool, since a buyer can word a request in ways the phrases
miss. In the plan's counts, `nurture` means held back like that, `support` a customer problem, `duplicate` the same person again within a day, `redelivered` a sign-up an
earlier run already handled, and `bad_shape` one that couldn't be read or is dated in the future. Nothing is assigned in the CRM and no
calendar hold is made: this version proposes them, and the rep acts from the plan. A sign-up from a known contact
is recorded as a touch, so outbound won't cold-email someone who just wrote in. Companies not yet in the
enrichment cache are looked up (paid) only with `ARGS=--paid-lookups`; webmail addresses never are.

Running it right after each scheduled `crm-sync` is safe: each sign-up is handled once. A scheduled run made
before `--sdr` was required now stops with a message saying so: add `--sdr` to it.

## 3d. CRM write-back (scores, owners, enrichment)

GTM Stack can write its answers into your CRM's own fields. It is **off until you turn it on**, every run is a
preview first (nothing sent), it writes only the fields you list, and each write can be undone.

1. **Make the fields** you want written (HubSpot: **Settings > Properties**, such as a number property
   `gtm_score`; Salesforce: a custom field such as `GTM_Score__c`).
2. **A key that can write them.** HubSpot: a service key or private-app token with, for each object written,
   `crm.objects.<obj>.read`, `crm.objects.<obj>.write` and `crm.schemas.<obj>.read` (`companies`, `contacts`,
   `deals`), plus `crm.objects.owners.read` to write owners. Salesforce: the app of section 1
   (its Consumer Key and Secret), run as a user with edit access to the fields; or an access token for one, which lasts a few hours. Best: a dedicated integration user (or key) that can edit only those fields, so the CRM itself
   refuses anything else. Keep it in the environment as `GTM_<TENANT>_...`, as for every connection.
3. **Connect, test, turn on.** `fields` is the allow-list, per warehouse object (`accounts`, `contacts`,
   `opportunities`). Contact details and record-keeping fields are refused. The test checks each listed field
   exists and is writable.

```sh
make integrations ARGS="--tenant acme connect hubspot-write --secret token=env:GTM_ACME_HUBSPOT_WRITE \
  --setting fields=accounts:gtm_score,hubspot_owner_id --setting score_field=gtm_score \
  --setting owner_field=hubspot_owner_id"
make integrations ARGS="--tenant acme test hubspot-write"
make integrations ARGS="--tenant acme enable hubspot-write"
```

Salesforce is `salesforce-write` with `--setting instance_url=https://<org>.my.salesforce.com` and, in place of the token,
`--secret client_id=env:GTM_ACME_SF_ID --secret client_secret=env:GTM_ACME_SF_SECRET`. It signs in on its own at each run.
(With an access token instead: `--secret token=env:...`, and a new one each time it runs out.)

4. **Preview.** From an outbound plan (each account's best score, and the owner GTM Stack picked when the CRM had
   none) or from a changes file (`{"crm": "hubspot", "changes": [{"object": "accounts", "record_id":
   "hubspot:123", "field": "gtm_score", "value": 42}]}`):

```sh
make crm-writeback TENANT=acme CRM=hubspot ARGS="--from-outbound out/outbound/hubspot/plan.json"
```

   An owner is only filled in where the record has none; a rep's owner is never replaced or cleared, and a lead
   with no score leaves the score field alone.
   It prints what would change (the first 20 as `record field: before -> after`) and saves
   `out/writeback/acme/hubspot/runs/<run>/preview.json`. A value already in the CRM is skipped, so running it
   again plans nothing new. More than `max_records` changes (default 100, at most 1,000) refuses the preview.
5. **Apply**, at a terminal, within 24 hours: `make crm-writeback TENANT=acme CRM=hubspot ARGS="--apply <run>"`.
   Type `yes <number of fields>` to send. A field someone changed after the preview is left alone. A preview made
   under other settings, on another portal or org, or with any change left out is refused.
6. **Undo**: `ARGS="--undo <run>"` previews putting each written field back (where the CRM still holds what was
   written); apply it the same way. Undo restores values, not what a write set off in the CRM (workflows,
   assignment rules, owner notifications).

`make integrations ARGS="--tenant acme disable hubspot-write"` stops a run before its next batch; undo still works
while it is off. Each run's rows
are in the `crm_writes` table of `out/warehouse.db` (kept when you disconnect, so writes can still be undone).

## 3e. Monthly CRM cleanup

Fixes empty, messy and misspelled fields and merges duplicate companies, contacts, leads and deals, with a person's yes on every change. **A merge can't be
undone**, so everything is saved before and after, and nothing is sent until the person you name confirms twice. It has
run on a live HubSpot test account and a live Salesforce test org with made-up records, not on a customer's CRM yet: run it on a test account first (a HubSpot test account or a Salesforce sandbox). How it works: [design](designs/16-crm-cleanup.md).

**Set up once** (HubSpot), on the write-back connection of section 3d:

1. Give its key `crm.objects.companies.read` and `.write`, `crm.schemas.companies.read`, `.read` and
   `.write` for contacts and deals too, and read access to what they are linked to (tickets; line items, quotes, invoices and
   custom objects if you use them). A kind the
   key can't read is named in the last question, because the before file won't list it.
2. Connect again with every setting, the two new ones too, then test and enable as before. `approver` is the sales manager who
   approves every merge. `max_merges=all` turns merging on, with no limit: one cleanup
   makes every merge with a yes. A number instead of `all` is the most one cleanup may make. Merging is off without it.
   `merge_records` is optional: it names the kinds to look for (`accounts,contacts,opportunities`; for Salesforce
   `accounts,contacts,leads`). Without it, all of them.
   `fields` lists the fields to clean:

```sh
make integrations ARGS="--tenant acme connect hubspot-write --secret token=env:GTM_ACME_HUBSPOT_WRITE \
  --setting fields=accounts:city,country,industry --setting approver='Ana Ruiz' --setting max_merges=all"
```

**To tidy phone numbers too**, name the phone fields with `--setting phones=contacts:phone,mobilephone` (Salesforce:
`contacts:Phone,MobilePhone`). They are never touched without it, and no digit ever changes. `--setting max_fixes=all` lets one
cleanup correct every field with a yes; without it `max_records` holds (100). A first cleanup of a big CRM needs it. For job titles
and company names add them to `fields`: `accounts:name,domain,city,country;contacts:jobtitle,company`.

For Salesforce it is `salesforce-write`, with `--setting instance_url=...` as in section 3d and Salesforce's field names
(`accounts:BillingCity,Industry`). Its user needs edit and delete access to accounts, contacts and leads, and must be able to
**see every field and every linked record of all three** (the permissions **View All Fields** on each and **View All
Data**): a merge drops what the user can't see, and we can't warn about it. The one thing we check for is DoNotCall and
HasOptedOutOfEmail: until the user can see and edit both, no contacts or leads are merged. In the steps below, use `CRM=salesforce`.

**Each month:**

1. `make crm-sync CRM=hubspot SYNC_ARGS="--mode full"`, so the lists are up to date.
2. `make crm-cleanup TENANT=acme CRM=hubspot ARGS=--list` writes `merges.csv` and `fixes.csv` in
   `out/cleanup/acme/hubspot/`. Type `yes`, `no` or `not sure` in the `decision` column, and the right value in
   `change_to`. A value we worked out from your own records is there already, with the reason in `why`. One we only think is
   right is in the last column, `guess`: a yes does nothing for it until you type it into `change_to`
   ([what it proposes](designs/26-field-cleanup.md#what-it-proposes)). Save as CSV UTF-8. Leave a doubtful pair empty. An empty field that a listed merge can fill says so, with
   the value, so you need not type it.
3. `ARGS=--plan` saves the before and after files and prints where. Read `after.csv`: `value_replaced` is what the CRM
   will no longer hold. Give the business its copy of the run's folder now.
4. `ARGS="--ask <run> --by 'Ray Pike'"` writes `merge-request.html` in the run's folder. Email it to the manager from your
   own mailbox. They open it on a computer, approve or skip each merge and correction, and reply with a signed code. Paste the reply into
   a text file, then `ARGS="--answer <run> --file answer.txt"`. Nothing can be merged before that.
5. `ARGS="--apply <run>"`, at a terminal, within 7 days of the plan. Type your full name, read what becomes
   permanent, and type the phrase it shows, such as `MERGE 2 AND CHANGE 40`.
   A mistyped name is asked for again, three times in all. Any other refusal ends the command and says how to start it again.
   `merges-planned.csv` in the run's folder has every merge on a line of its own.
6. **We suggest a small trial first.** With more than 10 merges it also shows a phrase such as `TRY 10 AND CHANGE 40`: typing
   that makes 10 merges, some of each kind, and stops. Any smaller number works too. Look at those records in the CRM, then
   give the same `--apply <run>` for the rest, within 7 days of the plan. Nobody has to: the full phrase does them all at once.
7. Leave the terminal open: it says which merge it is on. Each took about 23 seconds on a live HubSpot test account (16 to
   54) and 7 to 9 seconds on a live Salesforce test org, so 100 take about 40 minutes or 15, and 1,000 about 6 hours or 2.
   The last question says how long yours takes. When the CRM is down to 10% of its calls for the day, it waits and carries
   on by itself, so your other tools keep working. If it is cut off, `ARGS="--check <run>"`, then the same `--apply <run>`
   goes on with what is left.

`ARGS=--approvals` saves `approvals.csv`: who asked for each change, who approved or skipped it and when, who started it,
and what came of it.

| It says | Do this |
|---|---|
| `your manager has not been asked`, `has not answered yet` | Step 4 |
| `cut off or changed` | Copy the whole reply again, from `GTM-REVIEW` to `END` |
| `the answer to another request` | They answered an older page. Send them the newest one, or ask again |
| `that is not the passcode` | They mistyped it: ask them to answer again. If they lost it, `ARGS=--forget-passcode`, then ask again. The next page tells them it was cleared |
| `this is not what ... approved` | The plan is not the one they saw. Ask them again |
| `was cut off: check what it did first` | `ARGS="--check <run>"`, then the same `--apply <run>` for the rest |
| `of its calls for a day left`, `takes no more calls for now` | Nothing: it waits and carries on. If you stop it, go on later with `--apply <run>` |
| `the CRM refused 3 merges in a row` | It stopped to be safe. `result.csv` says why for each. Settle that, then `--apply <run>` for the rest |
| `is older than 7 days` | The records have had time to change. List and plan again |
| `whether it landed is unknown` | Wait 10 minutes, then `ARGS="--check <run>"`. It only reads. Never merge that pair by hand before |
| `need a look` | Open `result.csv` in the run's folder and compare the record in the CRM with `before.csv` |
| `what the list said of them no longer holds` | Something they were matched by changed, or their companies were not merged. List again and answer again |
| `WARNING: The leads were NOT looked at`, `can be merged yet: Salesforce hides ...` | Let the user read what it names (section 1), sync with `--mode full`, and list again |
| `products listed (line items)` | Both deals have products. Remove one deal's list in HubSpot if they are the same order, then list again |
| `someone changed it`, `skipped, changed since approval` | Nothing was written. List and plan again |
| `what this connection may see or edit ... changed` | Nothing was sent. Plan again, so the files hold the new fields too |
| `over this business's limit of ... (setting max_fixes)` | Say yes to fewer, or connect again with `--setting max_fixes=all` |
| `does not hold a phone number` | `phones` names a yes-or-no field. Take it out and connect again |
| `not merging ...` | It says why. Merge by hand in the CRM only if you are sure |
| `is missing` or `changed after it was saved` | Nothing was sent. Plan again, and don't open the files in a spreadsheet that saves them |

**Undo.** Corrections: `make crm-writeback TENANT=acme CRM=hubspot ARGS="--undo <run>"`, except on a record merged since.
A merge can't be undone. To get a record back, make a new one in the CRM with the values `before.csv` lists for its id,
and link the records listed beside it. In HubSpot its history stays with the merged record. In Salesforce an admin can
also take the deleted record out of the recycle bin while it is there, but its links have to be moved back by hand.

**The files are the only record of what was there.** Keep `out/cleanup/`; they hold the business's own CRM data, so keep
them private. Erasing one person (section 9) says how many cleanups may name them and leaves them to you. Offboarding
(section 10) deletes them, so hand the business its copy first.

## 3f. Clean CSV files

For a business that works from files. It gets a clean copy of each file, and its own files are never changed. Nothing has
to be connected or turned on.

1. `make csv-import FILES=...` with this month's files (section 2c), all of them together.
2. `make crm-cleanup TENANT=acme CRM=csv ARGS=--list`. Answer the two lists in `out/cleanup/acme/csv/` as in section 3e.
   A record with no id of its own is named by its file and row, such as `leads-row-12`.
3. `ARGS=--plan` makes the clean copies and prints where everything is. Read `after.csv`: it has every cell that differs.
4. `ARGS="--apply <run>"` within 24 hours. The person who may approve it types their full name, reads what it does, and
   types the phrase it shows. The clean files are then in the run's `clean/` folder.
5. Use the clean files from now on, and start from them next month.

In the run's folder, `before/` has the files as they were, and `taken-out/` has each row that was left out because another
row holds the same company, person or deal. Give the business the whole folder: if a clean file replaces its own, `before/` is the only
copy of what that said.

What a merge does in files: the rows of the company merged away take the kept company's name and website, and in the same
file its record id. A second row about it in the same file is taken out only when nothing it says would be lost sight of:
a row with another person, another order or anything else that is not a detail of the company stays, with the kept name
and its own record id. The row that stays gets its empty
cells filled from the other. A "do not contact" on one row goes to every row of that company that has the column. A row
never leaves a file because of a row in another file.

People and deals are on `merges.csv` too. A `yes` takes the second row out. The first keeps its own
values and gets the second's where it had none; the line you approve shows each value that is left out, such as another amount
or date, and `taken-out/` has the whole row. Every id that named the second row, in any of the files, names the first.
Pairs that look alike but can't be one row are in `look-alikes.csv`, with the reason. There is nothing to answer there: if
two of them are one person, make them one row in your own file and import again.

Two rows of one file that already have the same name and website, but say different things in another column, both stay.
They are not asked about: `out/cleanup/acme/csv/look-alikes.csv` lists them with the columns that differ. To make them one,
settle those columns in the file and import again.

A `no` is kept in `out/cleanup/acme/csv/said-no.json` and filled in for you next time. Change it on the list to take it back.

| It says | Do this |
|---|---|
| `changed or moved since the CSV import`, `the files were imported again` | Import again, then make the list again. Answers about the same records carry over on the page, and a `no` to a pair does here too |
| `an answer changed after run ... was planned` | `ARGS=--plan` again: an old run is never carried out |
| `not merging ...: its record id is on rows with different company names` | Give each company its own id in the file, and import again |
| `each says something of its own under ...`, `they are at different companies` (`look-alikes.csv`) | Both rows stay. If they are one, correct the row in your file and import again |
| `may name it by its record id, under ... and nobody can tell for sure` (`look-alikes.csv`) | Both rows stay. Look at the row it names: put the right id there, or take the id out, and import again |
| `has rows about both` (`look-alikes.csv`) | Another file tells the two apart, such as two orders' lines. If they are one, make them one there first |
| `the name that would stay has a semicolon in it` | Change the name in the file, and import again |
| `row N of ... may name it, and can't be read` | That row has more cells than the header. Fix it and import again |
| `is not saved as UTF-8` | Open the file, save it as **CSV UTF-8**, and import again. Only letters like é are at stake; other merges go on |
| `don't say "do not contact"` (last question) | That file has no column for it. Add one if someone works from that file alone |
| `stay beside the first` (last question) | Nothing, if they are orders or people. If they are one company twice, delete the row you don't want in the clean file |
| `fit no company, or more than one` (last question) | Look at each row named. If the company is wrong, put the right website or company id on that row in your file, and import again |
| `all in .../look-at.csv` (last question) | That list has every row and company the question warns about |
| `would not all read as one` (last question) | The file has no website or company id column. The rows have one name now, but the next import may still ask about them |
| `would be read differently from now on` (last question) | Two companies look alike now. Check the ones it names in the clean files before you say yes |

## 3g. Load a file into the CRM

Puts the companies, people and deals of your CSV files into HubSpot or Salesforce, and leaves out whoever is there
already. Nothing is ever deleted or merged. It has run only on made-up CRMs, so try it on a test account first. How it
works: [design](designs/19-csv-to-crm.md).

**Set up once**, on the write-back connection of section 3d:

1. HubSpot: give its key `.read` and `.write` for `crm.objects.companies`, `.contacts` and `.deals`, and
   `crm.schemas` read for the three. Salesforce: its user needs create and edit access to accounts, contacts and
   opportunities, read access to leads, and must see and edit **Do Not Call** and **Email Opt Out**. Otherwise people
   who asked to be left alone can't be marked, and are not loaded.
2. Connect again with every setting, and add `--setting approver='Ana Ruiz' --setting max_adds=5000`, then test and
   enable as before. `max_adds` is how many records one load may add or change. Loading is off without it.

**Each time** (or on [the page](page.md), with buttons):

1. `make crm-load TENANT=acme CRM=hubspot ARGS='--plan leads.csv'` reads the CRM and says what each row is. Nothing is sent.
2. Rows that may be someone the CRM has are in `out/load/acme/hubspot/check.csv`. Type `same` beside the record it is, or
   `new`, save as CSV UTF-8, and run step 1 again. Rows you leave empty are not loaded.
3. Read `to-add.csv`, `after.csv` (fields that change) and `differences.csv` (values that differ and stay) in the run's folder.
4. `ARGS='--apply <run>'` within 24 hours, with the approver at the terminal. They type their name, read what will
   happen, and type the phrase it shows, such as `ADD 1200 AND CHANGE 85`.
5. `result.csv` gives every row its record id, or why it was not loaded. `added.csv` lists the new records.

| Add to `--plan` | It does |
|---|---|
| `--replace accounts.industry` | The file's value replaces the CRM's in that column. Without it only empty fields are filled |
| `--fill-details` | Also fills empty emails and phone numbers of people the CRM has |
| `--dates mdy` or `dmy` | How dates like 03/04/2026 read, when the file doesn't show it |
| `--currency USD` | What your CRM counts in, when it has no currency field |
| `--mapping FILE` | Names your own columns and deal stages, as for the CSV import |

| It says | Do this |
|---|---|
| `whether the last records landed is unknown`, `was cut off` | Wait 10 minutes, then `ARGS='--check <run>'`. It only reads. Then plan the same files again: it goes on with the rest |
| `can't be told: several fit` | Two companies have that name. Put the right website on that row |
| `clean those up first` | The CRM has that record twice. Run the cleanup (section 3e), then load again |
| `your CRM has no deal stage` | Name it under `[csv.stages]` in a mapping file |
| `HubSpot holds each email address once` | Someone else in your CRM has that address. Correct the row or the record |
| `asked to be erased` | Take them out of your file too |
| `need a look` | Your CRM changed something as it was added. Compare the record with `to-add.csv` |

**Undo.** Changed fields: `make crm-writeback TENANT=acme CRM=hubspot ARGS="--undo <run>"`. New records stay: we never
delete one. `added.csv` lists them, so you can.

Workflows in your CRM run on new records too, such as a welcome email. Turn them off first if you don't want that.

## Your data on disk

`out/crm/<crm>/` holds the company's accounts and deals (contact emails only as hashes), on the machine that
ran the import. `crm-import` replaces it each run; `crm-sync` keeps it current. To delete it with proof, use
`make data ARGS="offboard ..."` (section 10); backups (section 8) are the only other copy.

Every command writes its files and folders so only the user who ran it can read them (the rep packets hold raw
emails). Files written before this rule keep their old mode, and a command that rewrites one in place keeps it
too; lock them down once with `chmod -R go-rwx out`.

## 4. When it fails

The command exits 1 and prints one line. It never prints the token or a record's contents.

| Message | Fix |
| --- | --- |
| `no token given` | Set the environment variable for that CRM |
| `token expired or invalid` | Make a new token. With `SALESFORCE_CLIENT_ID` set, Salesforce signs in again on its own; if it still fails, the Connected App's Run As user lost access |
| `salesforce sign-in: the client id or secret was refused, or the client-credentials flow is off` | Check the Consumer Key and Secret, and that **Enable Client Credentials Flow** and **Run As** are set (section 1). Right after setup, wait 10 minutes |
| `salesforce sign-in: HTTP <n>` / `no access token in the reply` | Salesforce is down or the URL is not the org's My Domain; try again later |
| `salesforce: no client id or secret given` | Set both `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET` (or neither, with `SALESFORCE_ACCESS_TOKEN`) |
| `another run is using this warehouse` | A run is still going; the next hour's run goes ahead once it ends |
| `the full pull would mark N of the M rows held before this run as deleted; check the token's access` | A full run would mark more than a tenth of a table, or more than 500 rows. Usually the token lost access or points at another portal or org; fix that. Merges made by our own cleanup don't count. If other records really were deleted, run once with `SYNC_ARGS="--mode full --allow-large-delete"`. Both planners stop after a failed or interrupted sync. The next sync runs in full, even if incremental was requested |
| `this computer's clock is N minutes off the CRM's` | Turn on automatic time (Mac: **System Settings > General > Date & Time**; Linux: `timedatectl set-ntp true`), then run again |
| `deletes: no good full run for two cycles` (not a failure) | Full runs keep failing (see the last failed run's message) while incremental runs carry on; fix that so deletes show again |
| `more than 10000 ... changed in the same millisecond; run a full sync` | A bulk update stamped more than 10,000 HubSpot records with one time: run with `SYNC_ARGS="--mode full"` |
| `the sync start time is unreadable` | The saved state is damaged: run with `SYNC_ARGS="--mode full"` |
| `warehouse.db is kept by crm-sync` (crm-import) | Use `crm-sync --mode full`, or give `crm-import` another `--out` |
| `mapping file ...` / `[hubspot.fields] ...` | The mapping file can't be read or a key is wrong; the message names the key |
| `next-page link is not a query page` | Salesforce's API changed shape; open an issue with the message |
| `unexpected <Type> while reading <crm>` | A bug or an odd reply; run again, and open an issue with the message if it repeats |
| `token refused` / `the token is missing a read scope` | Add the three read scopes, plus `forms` for HubSpot Forms (HubSpot), or Read access (Salesforce) |
| `the CRM's daily API limit is used up` | Wait for the limit to reset, or run off-peak |
| `a field is misspelled or hidden from this user (field-level security)` | Check the mapping file's Salesforce names, and give the integration user read access to them and to the fields in section 1 |
| `an object is hidden from this user` | Give the integration user Read on Account, Contact and Opportunity (and Lead, for the missed revenue list) |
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

## 7. Run health

Each `make crm-import` writes a health record, success or failure: `out/health/crm-import-<crm>-latest.json` (the
last run) and a line in `out/health/runs.jsonl` (the history). Each holds `ok`, the call counts, refusals and the
alerts that fired, never a URL, token or record. `make crm-watch` writes one too, as `crm-watch-<crm>`. Have the scheduler alert when `ok` is false, or when the latest file
is older than the schedule (a run that never started).

## 8. Back up and restore

For a business with its own folder (section 2), put `--out out/<business>` first in every `make data` command below.

Back up every warehouse in `out/` into `out/backups/`, each with its SHA-256:

```
make data ARGS=backup
```

Each warehouse has its own folder there: `hubspot`, `salesforce` or `csv` for an imported CRM, and `out` for
`out/warehouse.db`. To restore, stop any scheduled run, then list the backups (the newest is last in each folder):

```
ls out/backups/*/*.db
```

For a business with its own folder: `ls out/<business>/backups/*/*.db`. Restore one by its path, with your file's
name in place of this one:

```
make data ARGS="restore out/backups/hubspot/warehouse-20261222T053000000000Z.db"
```

It goes back to the warehouse it came from, here `out/crm/hubspot/warehouse.db`. The question it asks names that file:
check it before you type `restore`. If the backup doesn't say where it came from (one made before December 23, 2026),
or the folder has moved since, the restore is refused until you name the file to replace: add
`--db out/crm/hubspot/warehouse.db`, say, after the backup's path. Use `--db` to restore to a spare file too.

Backups use SQLite's online backup, so they are safe while a run is going. The newest 14 are kept
(`--keep N`). Run a backup daily from the scheduler, after the import, and copy `out/backups/` to the business's own
encrypted storage, `.sha256` files included. A restore checks the file's SHA-256 and SQLite's integrity check, asks you
to type `restore`, and keeps the replaced database as `warehouse.db.before-restore`, even one too damaged to open.

### Each month: the owner's results page

After the month ends, mark every inbox checked and run `make crm-sync`, then `make results TENANT=<business> CRM=hubspot`.
[results.md](results.md) has what each number means and what is never counted.

## 9. Erase one person

```
make data ARGS="erase --tenant <business>"
```

For a business with its own folder: `make data ARGS="--out out/<business> erase --tenant <business>"`.

Type the address at the prompt (it is hashed at once and never stored, printed or kept in shell history). It
removes the person from contacts, touches, inbound leads and email history in every warehouse, keeps their hash on
the do-not-email list, and the hashes of the phone numbers and LinkedIn pages seen beside it, so they are never contacted
again, and writes a receipt to `out/receipts/`. It also drops what `make crm-watch` keeps about their contact record, and
deletes the files given to the page (`out/page-files/`) and to the regular check (`out/regular-files/`), whose summary no longer
goes to this person, the lists in `out/lead-check/`, `out/slipping/` and `out/win-back/`, which hold names, the lists
in `out/triggers/`, any change the trigger database holds from the person's own LinkedIn page, and the missed revenue lists; the next
`make lead-check`, `make slipping`, `make win-back`, `make triggers` and `make missed-revenue` write them again. Also delete them in the CRM itself, which
GTM Stack only reads, and in your lead, proof and invoice files.

## 10. Offboard a business

```
make data ARGS="offboard --tenant <business>"
```

For a business with its own folder: `make data ARGS="--out out/<business> offboard --tenant <business>"`.

It deletes every imported CRM in the folder it works on (`out/` unless you give `--out`), whatever name you type, and
lists them first. Check the list is this business's before you confirm.

It lists every key to revoke (names only), asks you to type the business name, deletes the business's rows and its
imported CRM folders, the files given to the page, the `lead-check`, `slipping`, `win-back` and trigger lists and the monthly results pages, checks that nothing is left, and writes a receipt to `out/receipts/` to send the business.
If you cleaned this business's CRM, give it a copy of `out/cleanup/<business>/` before you confirm: it
holds the only record of the companies that were merged, and offboarding deletes it. The same goes for
`out/load/<business>/`, which lists what was added from its files.

If a [regular check](regular-check.md) was on, leave its computer on for an hour afterwards: the timer finds its schedule gone,
and removes itself and the keys it saved.

Then revoke the listed keys and the CRM token at each provider, and delete the `backups` folder in the
same place.

## Recovery and data ownership

Use one output folder per business. The first inbound run or erasure records the business in `brief-owner.json`, and
commands naming another business are then refused. A folder that already holds rep briefs from before this check
is refused until you confirm it: check that every CRM folder and run in it is that business's, then run
`make data ARGS="bind --tenant <business>"`. Data commands, CRM imports, syncs and inbound runs on one folder take
turns; if one says another run is using it, try again when that run ends.

- If an inbound run stops part-way, the briefs of every lead it handled are in that run's `packets.jsonl`, with their
  reps. Run it again for the rest: a handled lead is not routed twice.
- After a failed or interrupted sync, outbound and inbound runs are refused until a full sync passes. The next sync
  runs in full by itself. Fix the cause first; a large deletion still needs `--allow-large-delete`.
- If an erasure stops part-way, other data commands and planning runs are refused until you repeat it with the same
  address and the same `--db`. Keep `erased.json` in the output folder: it holds the hashes of erased people, so a
  sync, import, inbound run or restore doesn't bring them back. Delete them from the CRM, your form tool and any CSV
  files yourself.
- An offboard without `--db` deletes every inbound folder in the output folder. With `--db` it deletes only what
  belongs to the databases you name.
- Email limits are checked again at the moment of sending, after a person approves, so two runs can't both take the
  last place. A message skipped then uses no allowance. If a run stops while a message is `sending`, check its id with
  the email provider before following up; that id is never sent again.
