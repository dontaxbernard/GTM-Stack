# Service levels

What a business can expect from GTM Stack in production, how each target is measured, and what happens when one is
missed. GTM Stack runs on the business's own machine or scheduler, so each target is measured from files it writes
there (`out/health/`, `email-health`, the inbound plan) and checked by the business's scheduler.

| Service | Target (SLO) | Measured from | Window |
| --- | --- | --- | --- |
| CRM import runs | 99% of scheduled runs finish with `ok: true` | `out/health/runs.jsonl` | 30 days |
| CRM data freshness | The newest successful import is under 26 hours old | `out/health/crm-import-<crm>-latest.json` | Any time |
| Inbound routing | 95% of leads get a rep and a slot within 6 s; 100% get a call brief | the inbound plan's timings | 7 days |
| Sending safety | 100% of messages checked against do-not-email, domain blocks and the pause before they leave | `sends` (every message has a status) | Always |
| Sending pause | Sending stops within one run of bounces passing 2% or complaints passing 0.1% | `email-health` | Always |
| Opt-outs | Every opt-out on the do-not-email list within 2 days (Gmail's and Yahoo's rule) | `email-sync`, or `opt-outs-checked` for Gmail and Outlook ([email](email.md#opt-outs-within-two-days)); live sending refuses without either in the last 24 hours | Always |
| Restore | Data back within 4 hours (RTO), losing at most 24 hours (RPO) | daily `make data ARGS=backup` | Per incident |

## Error budget

99% of runs over 30 days leaves room for about 1 failed daily run a month. When a target is missed:

1. The failed run alerts a person (the scheduler's check on `ok`, and for the repo's own `audit`, an issue).
2. A second miss in the same window is an incident (see [incidents](incidents.md)): new features wait until the
   cause is fixed and a test covers it.
3. A sending-safety or opt-out miss has no budget. One miss stops sending until the cause is fixed.

## Checking them

The first command counts the failed runs in the last 30; the second shows the email rates and whether sending is
paused:

```
tail -n 30 out/health/runs.jsonl | grep -c '"ok": false'
make integrations ARGS="--tenant <business> email-health"
```

A scheduler's health check should alert when `crm-import-<crm>-latest.json` has `"ok": false`, or when the file is
older than 26 hours (a run that never started).
