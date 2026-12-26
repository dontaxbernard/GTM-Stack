# Incidents

What to do when something goes wrong in production. The first rule: stop the harm, then find the cause.

## Severity

| Level | Examples | Respond within | Who is told |
| --- | --- | --- | --- |
| Sev 1 | An email sent that should not have been (opted out, blocked domain, wrong content); personal data exposed; a key leaked | 1 hour | The business's owner and security contact, the same day |
| Sev 2 | Sending paused by bounce or complaint rates; CRM import failing two runs in a row; inbound leads not routed | 4 business hours | The business's GTM owner |
| Sev 3 | One failed run that the next run fixed; a wrong data-quality finding | 2 business days | Logged in the incident notes |

## Stop the harm (kill switches)

| Problem | Command | Effect |
| --- | --- | --- |
| Email going out that shouldn't | `make integrations ARGS="--tenant <business> disable <provider>"` | That mailbox stops sending at once, for every run |
| A key may have leaked | Revoke it at the provider first, then `disable <provider>` | The key stops working everywhere |
| Bad data from an import | `make data ARGS="restore out/backups/..."` ([steps](runbook.md#8-back-up-and-restore)) | The warehouse that backup came from goes back to it |
| Any doubt about live sending | Set `GTM_SENDING_MODE=mock` (or remove it) where the runs start | Every email provider acts as if in preview mode: nothing is drafted or sent. Calendar holds aren't covered: `disable` the calendar. Nor is the [regular check](regular-check.md)'s summary to the business's own people, which its timer sends: `disable` the mailbox |
| A computer with a regular check is lost, or its saved key may have leaked | Cancel the key in the CRM (delete the HubSpot private app, or turn off the Salesforce app) and the mailbox's key, then *Turn it off* on the page | Whoever has the key can't use it |

Sending stays paused after a bounce or complaint pause until a person runs `resume`. Don't resume until the list
that caused it has been cleaned.

## Steps

1. **Contain.** Use the kill switch above. Write down the time.
2. **Assess.** What happened, since when, how many records or messages. Use `sends --all`, `events`, `email-health` and
   `out/health/runs.jsonl`. These hold hashes and counts, so they can be shared without exposing anyone.
3. **Tell.** Use the template below, within the time in the severity table.
4. **Fix.** The fix ships as a pull request with a test that fails without it.
5. **Review.** Write the review within 5 business days of a Sev 1 or Sev 2.

## Audit freshness alarm

The `audit freshness` check on a pull request fails when the daily audit is off, its latest scheduled run failed
with no green run since, or no audit on `main` went green in 72 hours (it warns from 48).

1. Open Actions, audit. If the workflow shows as disabled, enable it.
2. Click Run workflow on `main`. A green run clears the check; re-run the pull request's checks.
3. If the audit is red, fix it in a pull request labelled `fixes-audit`. That pull request passes when its own
   audit run is green.
4. If GitHub could not be read (the check says so), re-run the check. There is no cached answer to fall back on.

## Message to the business

> **What happened:** one sentence, with the time it started and stopped.
> **Who or what was affected:** counts, never addresses.
> **What we did:** the kill switch and the time.
> **What happens next:** the fix and when it ships.

## Incident review

- Timeline (detected, contained, fixed), in the business's time zone
- Root cause, and why no test or check caught it
- The test or check added so it can't happen again
- Any change to the targets in [service levels](slos.md)
