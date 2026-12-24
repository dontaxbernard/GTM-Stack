# Implementation

How a business goes from signed pilot to GTM Stack running on its own CRM and schedule, in four weeks. Each week
ends with a check that has to pass before the next one starts.

## Before week 1

| What | Who at the business | Why |
| --- | --- | --- |
| A machine or private CI to run it, with full-disk encryption | IT | It holds the CRM copy (see [security](security.md)) |
| Mac or Linux, with Python 3.11 or newer, git and make on it ([on a Mac](runbook.md#get-python-git-and-make-on-a-mac)) | IT | GTM Stack is a Python command-line tool. A business that uses only [the page](page.md) needs no git or make: [the customer package](delivery.md#the-customer-package) installs it |
| A read-only CRM token (HubSpot service key or Salesforce integration user) | CRM admin | [Runbook, step 1](runbook.md#1-make-a-read-only-token) |
| A scheduler with a secret store (cron or launchd with Keychain, or a private CI) | IT | Keys never sit in files |
| A named GTM owner, and a security contact | GTM lead | Approvals and incidents |
| The sending domain's SPF, DKIM and DMARC records | IT or email admin | Needed before any live email ([email](email.md#before-you-start)) |

## Sizing

Tested on generated data at 250,000 accounts, 1,000,000 contacts and 200,000 deals (Dec 3, 2026): loading the
warehouse and scoring it took 12 seconds, used 1.8 GB of memory at peak, and made a 199 MB warehouse. Plan on 4 GB of
memory and 1 GB of disk per million contacts, plus backups. At that size, reading the CRM itself takes longest: the
CRM's own API rate limits set the pace (about 10,000 page reads for a million contacts), so schedule the first
full import off-peak.

## Week by week

| Week | Work | Exit check |
| --- | --- | --- |
| 1. Install and read | Install a release ([delivery](delivery.md#deploying-to-a-business)), run `make crm-import`, review the scorecard, the proposed merges and the records to fix with the GTM owner | The scorecard runs on the real CRM, and the owner agrees with what it flags |
| 2. Schedule and protect | Schedule the daily import and backup (below), turn on the health check, run one restore to a spare folder | 5 straight scheduled runs with `ok: true`, and one restore done |
| 3. Connect | Connect enrichment, calendar, email (draft mode) and, if wanted, the business's own AI model; run each `test`; run `evaluate` on the model | Every connection passes `test`; the model passes the golden set; one draft reviewed |
| 4. Go live, gated | Domain blocks and suppression lists loaded, then live sending turned on at a low daily cap; every send approved by a person | First live sends delivered with no bounce or complaint pause; the owner signs off |

Live sending and any CRM write wait for the business's yes, every time.

## Roles

| Task | GTM Stack team | Business |
| --- | --- | --- |
| Install, schedule, health checks | Does it | IT approves the machine and the scheduler |
| Tokens and keys | Explains the scopes | Creates and owns them |
| Data-quality review | Prepares it | GTM owner decides on merges |
| Turning on live email | Sets the caps | GTM owner says yes |
| Incidents | Runs [the steps](incidents.md) | Security contact is told |

## Scheduling

Run as the user who owns the keys. Each job writes `out/health/`, so the scheduler can alert on `"ok": false`.

**cron (Linux).** Run `crontab -e` and add these lines. Keys come from a root-only file the job reads first:

```cron
# 05:30 daily: import the CRM, then back up
30 5 * * * cd /opt/gtm-stack && . /etc/gtm-stack/env && make crm-import CRM=hubspot && make data ARGS=backup
# 05:15 daily, if sending: read SendGrid or Mailgun opt-out and bounce lists first
15 5 * * * cd /opt/gtm-stack && . /etc/gtm-stack/env && make integrations ARGS="--tenant acme email-sync"
```

`/etc/gtm-stack/env` holds `export HUBSPOT_TOKEN=...` lines, owned by that user, mode `600`.

**launchd (macOS).** Keys stay in Keychain. Save this as `~/Library/LaunchAgents/com.gtmstack.crm-import.plist`, then
run `launchctl load ~/Library/LaunchAgents/com.gtmstack.crm-import.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.gtmstack.crm-import</string>
  <key>ProgramArguments</key><array>
    <string>/bin/zsh</string><string>-c</string>
    <string>cd ~/gtm/GTM-Stack &amp;&amp; HUBSPOT_TOKEN="$(security find-generic-password -a gtm -s HUBSPOT_TOKEN -w)" make crm-import CRM=hubspot &amp;&amp; make data ARGS=backup</string>
  </array>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>5</integer><key>Minute</key><integer>30</integer></dict>
  <key>StandardErrorPath</key><string>/tmp/gtm-crm-import.err</string>
</dict></plist>
```

**Private CI.** Only in a private copy of this repository, never this public one. The scheduled workflow runs
`make setup`, then `make crm-import CRM=hubspot` with `HUBSPOT_TOKEN` from that repository's secrets, and keeps
`out/` out of artifacts and logs.

## Done means

- Every pilot gate in the readiness scorecard passes on the business's own setup
- The business has the runbook, service levels, incident steps and support terms
- Its security contact has the [security pack](security.md)
