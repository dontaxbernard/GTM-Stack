# GTM Stack

GTM Stack runs a B2B company's go-to-market data and outreach as code. It grades the CRM, turns buying signals
into qualified leads with an owner and a ready sequence, sends outbound email behind limits that protect the
sending domain, and gets inbound leads to the right rep with a call brief before the first call. Every write to a
CRM, calendar or inbox waits for a person's yes.

Architecture, each module's metric and the quality gates: [OVERVIEW.md](OVERVIEW.md). Day-to-day operation:
[docs/runbook.md](docs/runbook.md). What runs on a pull request, on merge and on a schedule:
[docs/delivery.md](docs/delivery.md). Going live at a business: [implementation](docs/implementation.md),
[security and data handling](docs/security.md), [service levels](docs/slos.md), [incidents](docs/incidents.md) and
[support](docs/support.md).

## The problems it solves

| Funnel stage | The pain | What GTM Stack does |
| --- | --- | --- |
| CRM data (every stage) | Duplicate accounts, missing owners and contacts tied to no account break routing, scoring and reporting | Reads HubSpot or Salesforce read-only, scores completeness and the duplicate rate, and proposes merges a person approves |
| Top of funnel | Reps start the day with a cold list while funding, hiring and product-usage signals sit unused | Finds accounts with a fresh buying signal that fit the target profile, routes each to its owner (or a rep by round robin when it has none), and writes a checked three-email sequence for each |
| Outbound | One bad list puts the domain in spam for everyone, customers included | Suppression lists, bounce and complaint handling, a per-company daily limit, domain blocks and an automatic pause, before any message leaves |
| Inbound | The warmest leads go cold while someone looks up the company, the owner and a free slot | Qualifies each form or email, picks a rep and a meeting slot inside a 6-second budget, and writes the rep a brief |
| AI answers | A model's answers drift, and nobody notices until a rep repeats a wrong one | Account answers with citations, checked against a golden set on every pull request, with drift alerts |

## How it works

```mermaid
flowchart LR
    CRM[(HubSpot / Salesforce)] -- read-only --> WH[(Warehouse<br/>SQLite, Postgres-compatible SQL)]
    ENGINE[GTM Engine<br/>sealed tests, lessons] -. read-only .-> WH
    WH --> DQ[Data-quality scorecard<br/>and proposed merges]
    WH --> OUT[Signal-based outbound<br/>leads, owner, sequence]
    WH --> IN[Inbound routing<br/>rep, slot, call brief]
    WH --> COP[Account copilot<br/>golden set, drift]
    ENR[Apollo, PDL, ZoomInfo<br/>the business's own keys] -- firmographics --> OUT
    ENR -- firmographics --> IN
    OUT --> SAFE{Domain protection<br/>suppression, limits, pause}
    SAFE -- a person's yes --> MAIL[Gmail / Outlook /<br/>SendGrid / Mailgun]
    MAIL -- bounces, complaints, opt-outs --> SAFE
    IN -- a person's yes --> CAL[Rep calendars]
    GUARD[[Guard: reads on an allow-list,<br/>writes need a yes, retries,<br/>dead-letter queue]] --- MAIL
    GUARD --- CRM
    GUARD --- CAL
    GUARD --- ENR
```

Every outside call goes through one guarded client: reads on an allow-list, writes only after a person's yes,
anything unknown refused, with retries, idempotency keys and a dead-letter queue that keeps failed records for
replay. Keys stay in the environment; only references such as `env:GTM_ACME_APOLLO_KEY` are saved.

## What runs, and when

| When | What |
| --- | --- |
| Every pull request | Lint, strict types, Bandit, pip-audit, tests on Python 3.11 to 3.13 at 100% line and branch coverage, each module's gate against planted problems, the eval gate, a secret scan and CodeQL. CodeRabbit and an owner review it. |
| Every merge to main | The same checks again, then the tested commit is published as a release with a SHA-256 checksum |
| Daily | A data-quality audit on fresh sample data, and a scan of the pinned dependencies for new advisories |
| Weekly | Secret scan, CodeQL, OpenSSF Scorecard, and Dependabot updates |
| On the business's own scheduler | `make crm-import`, and `make integrations ARGS="--tenant <id> email-sync"` before each sending run, with keys from that scheduler's secret store |

This repository is public, so its scheduled and pull-request Actions run only on sample data. The one live check,
`crm-live-check`, is started by hand from main and reads a test CRM. A business's real CRM is read on its own machine.

## Protecting the sending domain

- **Do-not-email list.** Hard bounces, spam complaints and opt-outs suppress the address at once; three soft
  bounces in 30 days do too. SendGrid's and Mailgun's own lists are read by
  `email-sync`, and live sending through them won't start unless the lists were read in the last 24 hours. Gmail
  and Outlook bounces and complaint reports are read from saved .eml files. The list exports and imports as JSON
  lines (hashes only), with scopes and expiry for soft entries.
- **List checks.** Outbound refuses a list with a contact whose address wasn't verified in 180 days (warns after
  90), unless a person overrides it, and drops the lowest-scored leads at any company over 20% of the list.
- **Automatic pause.** Sending stops for the whole business when hard bounces pass 2% or complaints pass 0.1% of
  the last 7 days' sends (at least 2 addresses either way; under 50 sends, the rate is taken over 50), and stays stopped until a person resumes it.
- **Per-company limit.** At most 3 messages to one company in 24 hours (configurable), and a daily cap per sender (50 by default).
- **Domain blocks.** Customers, partners and competitors, with their subdomains, are never emailed.
- **Each message once.** A message id is sent at most once, even when a run retries or two runs overlap.
- **Opt-out in every message.** A postal address and an opt-out line, plus a `List-Unsubscribe` header (one-click
  when the business has an unsubscribe page). Outlook doesn't allow the header, so Outlook messages carry the
  footer only.
- **Off by default.** A new email connection only previews. Drafts and live sends are turned on deliberately,
  and each live send waits for a person's yes.

Details: [docs/email.md](docs/email.md).

## Results

**Live API runs (as of Dec 22, 2026):**

| What | Result |
| --- | --- |
| HubSpot, read-only import | Ran against a live HubSpot account: 1 company, 2 contacts, 0 deals. 6 of 8 data-quality checks passed. The 2 that failed flagged real gaps in that data: the company had no owner, and key fields were empty. |
| HubSpot, scheduled sync | Ran against the same live account (2 companies and 2 contacts by then): a full read, an incremental run that picked up a new contact, a deleted contact marked as deleted, and quiet runs that read nothing. Nothing was written to HubSpot. |
| Gmail | 1 test draft created in the sender's own mailbox, and 2 test emails sent (below) |
| Outbound email | 2 sent, 0 of them to prospects. Both were tests on Dec 22, approved by a typed yes and sent through Gmail. One was planned from a one-row CSV file, went to an address the owner controls and was confirmed as arrived. The other was `email-test`, to the sending mailbox itself. There are no reply, bounce or meeting numbers yet. `email-health` reports them once there are. |

**On generated sample data** (2,000 fictional accounts with planted problems and an answer key, checked on every
pull request; not real customer results):

| Module | Result |
| --- | --- |
| Data quality | 80 of 80 planted duplicate accounts found, 0 false finds on clean data. Duplicate rate 3.8% now, 1.3% once the 54 safe merges are approved. |
| Signal-based outbound | 223 qualified leads routed to a rep with a ready sequence |
| Integrations | Records lost, doubled or forged under planted failures: 200 / 6 / 3 with single tries and no checks; 0 / 0 / 0 with the guarded client |
| Account copilot | 94.4% (34 of 36) on the golden set with a stand-in model; weaker prompts blocked in CI |
| Inbound routing | Slowest lead under planted outages (simulated timings) gets its brief in 4.25 s and a rep and slot in 4.4 s (6 s budget), against 43.65 s with batch retry settings |

**On bad rows planted in made-up CSV files** (5 of each kind, one kind at a time among rows that are right, checked on
every pull request). Caught means the row is listed or counted for a person, put right, or kept from doing harm: no
signal, no email, no sales rep. The right rows around them all came through; the only ones flagged were the other half
of a proposed merge.

| Step | Mistakes the checks were built for (`tests/cli/test_planted_rows.py`) |
| --- | --- |
| Import | 170 of 170 planted bad import rows caught |
| Buying signals | 30 of 30 planted bad signal rows caught |
| Outbound email | 85 of 85 planted bad email rows caught |
| Website sign-ups | 85 of 85 planted bad sign-up rows caught |

That table shows fit, not what a new file will do. Two sets of other mistakes, by the same author, show more:

- **First fresh set** (`test_fresh_rows.py`): 128 of 205 on the first try. The misses were then fixed, so today
  205 of 205 fresh bad rows caught.
- **Second fresh set** (`test_fresh_rows_2.py`), written after those fixes and scored once:
  103 of 145 second-set bad rows caught. Missed: a person's address in a company's name, a menu prompt left as the industry, "out of business" in
  a name, a person at a listed company linked to none, a letter O typed for a zero, a slash in an address, 3 of 5
  practice companies, and 9 of 15 pitches and scams in new words.

**On bad leads planted in a made-up list, before paying to look anyone up** (`make lead-check`,
`tests/outbound/test_buy_gate.py`; 5 of each kind among 25 that are right, and every right one passed):

- Mistakes the check was built for: 105 of 105 planted bad leads kept off the buy list.
- Others by the same author, written afterwards and scored once: 45 of 70 fresh bad leads kept off. Missed: two outdated
  databases that agree, a last day, "open to work" or "in memoriam" added to a title, and two people in one name.

**On who to contact first** (`make triggers`, our own internal tool, not in the customer package;
`tests/outbound/test_triggers.py`; made-up companies, 5 of each kind):

- Rows that look like a second change and aren't, such as an old purchase, a sales job open for months or one rep leaving:
  75 of 75 planted traps kept off the contact list, and 40 of 40 real changes put on it. The
  rules and the traps have one author, so this shows the rules work as written, not that the points are right.

**On the missed revenue list** (`make missed-revenue`, `tests/revenue/`; made-up records, no live CRM yet):

- 365 of 365 planted wrong rows kept off the list or marked to check first (73 kinds, 5 of each: a deal someone is talking
  to, a company that bought since, a person who asked not to be contacted).
- 1,000,000 random CRMs (HubSpot, Salesforce and CSV in turn; 5.3 million deals and 4 million people) gave the right list
  every time on the final rules, against an answer worked out by separate code (`python -m tests.revenue.stress`). That
  proves the rules are followed, not that they are the right rules: an earlier 300,000 runs passed while deals still
  ignored the CRM's own "do not call", because the answer had the same gap. 6,000 more went through the database and the
  command twice.

**On the slipping customers list** (`make slipping`, `tests/revenue/`, `tests/scale/`; made-up invoices, no real accounting
file yet):

- Three made-up companies of 40,000 customers each, one per export layout, 1.0 to 1.9 million rows a file: every customer
  planted as stopped or ordering less was found, with the right dollars where the test checks them, and 5 of about 37,000
  steady customers were listed by mistake outside "check first". Those steady customers order evenly. Ones who order at
  random times are listed by mistake more often: 3 to 6 in 100.
- Mistakes in the file the rules were built for: 130 of 130 planted bad invoice rows caught (26 kinds, 5 of each).
- Others by the same author, written afterwards and scored once: 15 of 50 fresh bad invoice rows caught, and 20 of 50 today.
  Missed: a payment typed as an invoice, one invoice under two numbers, a customer under a whole new name or initials,
  an invoice written off, and our own company as a customer.

**On winning customers back** (`make win-back`, `tests/revenue/`, `tests/scale/`; made-up customers, no live CRM yet):

- 60 of 60 planted mistakes kept from being ready to contact (12 kinds, 5 of each: another company with the same name, a no on
  another record of the same person, an only contact who left). In 25 of 25 messy but good records it still found the buyer.
- Three made-up CRMs of 40,000 leads (one each through CSV, HubSpot and Salesforce), checked by separate code: no contact
  from the wrong company, and nobody given for email who opted out.

What catching bad rows in files costs in rows that are right:

- **Signals.** News about another company of the same name looks like news about yours, so every signal that names a
  page off the company's own website waits until a person confirms the site, real ones too. LinkedIn pages are held.
- **Sign-ups.** Messages are read by their phrases. A buyer who asks for a demo or a price gets through; one who doesn't
  may be held back: 6 of 15 second-set buyers reached a rep. Each one held is named in `held.jsonl` for a person to read.

## Known limitations

- Outbound and inbound run on the synced CRM (`make outbound-run` and `make inbound-run`, runbook sections 3b
  and 3c). The copilot's own commands still run on the sample warehouse.
- CRM write-back (scores, owners and enrichment, into HubSpot or Salesforce) is built and off by default. It has not
  written to a live CRM yet.
- The monthly CRM cleanup (`make crm-cleanup`, runbook section 3e) corrects fields and merges duplicate companies, contacts,
  leads and deals in HubSpot and Salesforce after the sales manager approves each merge (Salesforce has no way to merge deals). For CSV files it makes a clean copy of each and never changes the originals. A merge can't be undone, so everything is saved first. It has run
  live only on a HubSpot test account (22 merges) and a Salesforce test org (554), both with made-up records.
  The manager's step is newer than those runs: it has run only on simulated CRMs ([how it works](docs/designs/21-manager-approval.md)).
- One cleanup merges every duplicate with a yes, with no limit. It has done so for 40,000 made-up leads only on simulated
  CRMs. Merging is one pair at a time, so thousands of merges take days (HubSpot about 160 an hour, Salesforce about 450):
  the computer has to stay on, and it goes on where it stopped when it was not.
- HubSpot has said it stops supporting the address this reads linked records from on March 30, 2027. It has to move before then.
- Loading a file into HubSpot or Salesforce (`make crm-load`, runbook section 3g) has run only on simulated CRMs, up to
  40,000 leads. On a messy list about one row in eighteen waits for a person to say whether it is someone the CRM has.
- Salesforce import and cleanup have run live only on one free test org with made-up records; the rest only against
  made-up replies in its API's format. It needs an edition
  with API access; Salesforce sells that as an add-on, or not at all, on some smaller plans.
- `make outbound-send` sends the first email of each planned lead after a person reads the batch and types yes. It is
  tested against each provider's published API and has sent one live email, through Gmail. Follow-ups
  (`ARGS=--follow-ups`) haven't gone out live yet, and stop on a reply only once a person records it.
- Gmail and Outlook bounces, replies, and opt-outs that reach the business's own inbox are recorded by a person.
  GTM Stack doesn't read mailboxes, but live Gmail or Outlook sending won't start unless a person marked the opt-out
  mailbox checked in the last 24 hours.
- LinkedIn notes and calls are done by a person: `make by-hand` lists them, records the answers and counts them per test
  version ([docs/by-hand.md](docs/by-hand.md)). It knows only what is recorded, and hasn't run on a live campaign yet.
- Clay reaches GTM Stack through the CRM: map the fields Clay fills with `MAPPING=` (runbook, section 3b). Clay's
  webhook, which posts rows straight in, needs a public address the hosted app will serve. Neither path has run
  live yet. ZoomInfo is experimental: its access tokens expire and its sign-in isn't built.
- Enrichment, calendars, Outlook, SendGrid and Mailgun are built and tested against each provider's published API.
  Of the bring-your-own connections, only Gmail has run on a live account so far: one draft and two test emails.
- The copilot's sample score measures retrieval and prompts with a stand-in model. A business's own model is
  measured on the same golden set before it can be turned on.
- Email is drafted or sent only with `GTM_SENDING_MODE=live` on the machine that sends ([docs/email.md](docs/email.md)).
- Billing data is still a mock, and inbound latencies are simulated from fixed timings.
- CSV files feed the scorecard, proposed merges, records to fix and outbound email in the business's own words
  ([docs/email.md](docs/email.md)). `inbound-run` doesn't read them yet. An opt-out is only as current as the file. Each tool's column names come from its documentation and common exports, not yet from a customer's own files;
  a mapping file names any that differ.
- `make results` writes the owner's monthly page. It shows the order things happened in, not proof that our message was
  the reason, and "Not measured" for what nobody checked. It has run on made-up data only ([docs/results.md](docs/results.md)).
- `make crm-watch` compares one read of the CRM with the last. It has run only on made-up records so far, and refuses
  rather than guess when a read failed or too much changed at once ([docs/crm-watch.md](docs/crm-watch.md)).
- `make regular-check` looks on a schedule and saves a key that can only read. A computer that is off can't email anyone. It has run
  only on made-up CRMs, on Linux and with stand-ins for a Mac's programs ([docs/regular-check.md](docs/regular-check.md)).
- `make lead-check` reads the proof a person collected; it doesn't open the pages, so made-up proof passes. It can't stop
  someone from buying a lookup in the provider's own app without running it ([docs/lead-check.md](docs/lead-check.md)).
- `make triggers` (internal, not part of what customers buy) ranks what a person wrote down; it doesn't open the
  pages, find changes by itself or know who you emailed or called, so say so with `--contacted`. The points are our judgment: no customer's results stand behind them yet
  ([docs/triggers.md](docs/triggers.md)).
- `make missed-revenue` knows only what was logged in the CRM or file: a call nobody wrote down looks like silence, so a deal with
  no activity date is marked to check first. HubSpot has no standard "do not call" field: map yours, or it warns. Lost
  reasons and lead statuses are read as common English words. It hasn't run on a live CRM yet
  ([docs/missed-revenue.md](docs/missed-revenue.md)).
- `make slipping` knows only the invoices it is given; `make win-back` adds the CRM. It has read no real accounting system's export yet; the column names come from what
  each system documents ([docs/slipping.md](docs/slipping.md)).
- `make win-back` matches customers to the CRM by name, reads English job titles, and sends one email with no follow-ups from
  the one connected mailbox, not each account owner's. HubSpot shows no numbers until its "do not call" field is mapped. It
  hasn't run on a live CRM yet ([docs/win-back.md](docs/win-back.md)).
- It runs from the command line on a Mac or Linux machine, not Windows; there is no hosted app yet.

## Lessons from building it

- **Plant the answer before measuring.** Sample data with known duplicates, stale signals and outages makes
  every result checkable on every pull request, so a number can't drift quietly.
- **Fail closed at one choke point.** One guarded client for every outside call made "never write without a yes"
  a single rule to test, not a habit spread across modules.
- **Protect the domain before the first send.** Bounces and complaints are cheap to handle and expensive to
  recover from, so the pause and the limits shipped before the first live send.
- **Measure only what is true.** Results are split into live and sample. Live reply and meeting rates stay blank
  until real email has gone out to prospects.

## Connect your CRM

Read-only: the connector declares reads only, so it can't change anything in your CRM, and it never stores a
contact's email (only its SHA-256). Give it a token that can only read, too:

| CRM | Settings (environment variables) | Token needs |
| --- | --- | --- |
| HubSpot | `HUBSPOT_TOKEN` | A service key with only `crm.objects.companies.read`, `crm.objects.contacts.read`, `crm.objects.deals.read` |
| Salesforce | `SALESFORCE_INSTANCE_URL` (`https://<org>.my.salesforce.com`), then `SALESFORCE_CLIENT_ID` and `SALESFORCE_CLIENT_SECRET` (an External Client App; signs in again on its own) or a ready `SALESFORCE_ACCESS_TOKEN` | An integration user with read-only access to Account, Contact, Opportunity and Lead |

On a Mac or Linux machine with Python 3.11 or newer
([how to get it on a Mac](docs/runbook.md#get-python-git-and-make-on-a-mac)), set up once, then import
(`CRM=salesforce` for Salesforce):

```
make setup-crm
make crm-import CRM=hubspot
```

If `python3` is older than 3.11, the first command is `make setup-crm PYTHON=python3.13`.

It writes these to `out/crm/<crm>/`:

- `scorecard.html` (also `.md` and `.json`): the data-quality checks, each pass or FAIL
- `proposed_merges.csv`: each pair of company records that look like one, which to keep and why, with an empty
  `decision` column for the person who approves. Nothing is merged; someone does that in the CRM
- `records_to_fix.csv`: each company with a missing field, those with the most deals first, and each contact or deal linked to no company
- `warehouse.db`: the copy of the CRM the other commands read

This list is for companies only. The monthly cleanup (runbook, section 3e) also covers contacts, leads and deals.

`make crm-load TENANT=acme CRM=hubspot ARGS='--plan leads.csv'` loads a file into HubSpot or Salesforce: it leaves out
whoever is there already, shows every change, and adds the rest once a named person confirms (runbook, section 3g).

No CRM connection? Drop in CSV files instead: exports from HubSpot, Salesforce or Clay, or a spreadsheet of leads.
Nothing leaves your machine, and the same scorecard and lists land in `out/crm/csv/` (runbook, section 2c).

```
make csv-import FILES="companies.csv contacts.csv deals.csv"
```

`FILES` can also be one lead list, or a folder of files. `make crm-cleanup TENANT=acme CRM=csv ARGS=--list` then starts
a cleanup of them: you get a clean copy of each file, and your own files are never changed (runbook, section 3f).

`out/` holds your real data and is never committed. Step-by-step token setup is in the runbook.

`make crm-watch CRM=hubspot` after a sync or import lists only the duplicates, missing details and wrong-looking values
that are new since the last check ([docs/crm-watch.md](docs/crm-watch.md)). It reads and reports, and changes nothing.
`make regular-check` does the reading, the check and the lists by itself on a schedule, and can email your own people a
summary ([docs/regular-check.md](docs/regular-check.md)).

`make missed-revenue TENANT=acme CRM=hubspot` turns that copy into a call list: open deals gone quiet, lost deals worth
another try and leads nobody followed up with, each deal with its own value from the CRM, the biggest first
([docs/missed-revenue.md](docs/missed-revenue.md)). It works the same for Salesforce and CSV files, and sends nothing.

`make slipping TENANT=acme FILES=invoices.csv` reads the invoices your accounting system exports and lists the customers who
stopped ordering or order less than they did, in dollars, the biggest of each kind first ([docs/slipping.md](docs/slipping.md)). It
needs no CRM, sends nothing and changes nothing.

`make win-back TENANT=acme CRM=hubspot FILES=invoices.csv NAME="Acme Supply"` adds whom to contact at each of them, who owns
the account, and an email ready to send ([docs/win-back.md](docs/win-back.md)). Anything unsure is marked to check first, whoever
asked to be left alone is never put forward, and nothing is sent without `--send` and a typed yes.

To keep the warehouse current, schedule `make crm-sync CRM=hubspot` (hourly, say): it reads only what
changed since the last good run, marks deleted records once a day (it never removes a row), records every run and writes
`status.json` for a monitor. Add `MAPPING=crm-mapping.toml` to read your own fields, including the ones Clay
fills in the CRM, your deal stage names and your segments. See the runbook, sections 2b and 3b.
`make outbound-run CRM=hubspot` then plans today's outbound leads from the synced CRM, and
`make inbound-run CRM=hubspot ARGS="--form <form id> --sdr <rep>"` routes your website sign-ups against it,
sending those from companies with no owner to the reps you name (runbook section 3c); neither sends or writes
anything. `make outbound-send TENANT=acme CRM=hubspot` shows the plan's first emails in full and sends exactly those
once you type yes, through the email account you connected ([docs/email.md](docs/email.md)).

At the end of a month, `make results TENANT=acme CRM=hubspot` writes one page for the owner: records fixed, meetings,
new and won deals that came after our outreach, and which messages won their test
([docs/results.md](docs/results.md)). It reads only.

## Connect your own accounts

Before you pay anyone for emails or phone numbers, `make lead-check LEADS=leads.csv` says which leads are shown to be
real, still at the company and in the job, and what the lookups would cost
([docs/lead-check.md](docs/lead-check.md)). It buys nothing.

Connect Apollo or People Data Labs with your own account (ZoomInfo experimental; Clay waits on the hosted app) ([docs/integrations.md](docs/integrations.md)).
Inbound routing can hold time on the reps' own Google or Outlook calendars ([docs/calendar.md](docs/calendar.md)).
The copilot can answer with your own AI model, turned on only after it passes the golden set
([docs/llm.md](docs/llm.md)). Outbound email goes through your own Gmail, Outlook, SendGrid or Mailgun
([docs/email.md](docs/email.md)). All of it is `make integrations ARGS="..."`.

## Install and run

Full setup needs Git access to the pinned GTM Engine repository. To try the sample audit without it, run
`make setup-crm`, then `make audit`: the planted failures are expected, and the last lines confirm each was found and
the clean data passes. A local `ENGINE_SRC` folder is for experiments and does not verify the installed commit.

Get the code:

```
git clone https://github.com/dontaxbernard/gtm-stack
cd gtm-stack
```

Pick a release from the [Releases page](https://github.com/dontaxbernard/gtm-stack/releases), put its tag in place of
`TAG` ([docs/delivery.md](docs/delivery.md)), then set up, test and run the demo:

```
git checkout TAG
make setup
make test
make demo
```

- `make setup` makes the virtual environment with hash-checked pins and the GTM Engine at its pinned commit. If
  `python3` is older than 3.11, use `make setup PYTHON=python3.13`
  ([how to get it on a Mac](docs/runbook.md#get-python-git-and-make-on-a-mac)).
- `make test` runs ruff, mypy strict, Bandit, pip-audit and pytest at 100% coverage.
- `make page TENANT=<business>` opens GTM Stack as a page with buttons instead of commands ([docs/page.md](docs/page.md)).
- `make customer-package ENGINE=../gtm-platform` makes a zip a business installs from by opening one file
  ([docs/delivery.md](docs/delivery.md#the-customer-package)). Not run on a real Mac yet.
- `make demo` runs every module end to end on sample data, and exits 1 if any answer is wrong.

`make setup` installs the engine from GitHub at commit `ebd4373`; `make setup ENGINE_SRC=../gtm-platform` uses a
local checkout instead. `make audit`, `make outbound`, `make reliability`, `make eval`, `make copilot` and `make inbound` run one module.
`make demo` writes to `out/` (never committed), including the scorecard at `out/scorecard.html`.

## What's here

Code lives in `src/gtm_stack/`, one folder per job, in layers that only use the layers below them; a test
enforces it. Every folder and the rules: [src/gtm_stack/README.md](src/gtm_stack/README.md). The GTM Engine
(sealed outreach tests and lessons) is a pinned dependency at commit `ebd4373`, read only through its own schema
and seal checks; see [OVERVIEW.md](OVERVIEW.md).

Rules the code keeps: no real company data in the repository; contact emails hashed in the
warehouse, readable only in local rep briefs; standard library only in `src/` unless a dependency is approved; every refusal path tested.

## License

Proprietary. All rights reserved: see [LICENSE](LICENSE). The repository being public grants no right to use,
copy, modify or distribute it.
