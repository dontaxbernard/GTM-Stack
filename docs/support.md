# Support

GTM Stack is supported by Wade Compliance Solutions LLC. The support contact is named in each business's pilot
agreement. Security issues go through private vulnerability reporting ([SECURITY.md](../SECURITY.md)), never a
public issue.

## Response times

Business hours are Monday to Friday, 9:00 to 17:00 Pacific, excluding US public holidays.

| Severity ([definitions](incidents.md#severity)) | First response | Update cadence | Target fix |
| --- | --- | --- | --- |
| Sev 1: wrong email sent, data exposed, key leaked | 1 hour, any day | Every 2 hours until contained | Contained the same day |
| Sev 2: sending paused, import failing, leads not routed | 4 business hours | Daily | 2 business days |
| Sev 3: a single failed run, a wrong finding, a question | 2 business days | When it changes | Next release |

## What to send

- What happened and when, in your time zone
- The command and its one-line output (outputs never show tokens or addresses)
- `out/health/*-latest.json` and the release tag you run (`git describe --tags`)

Never send a token, a key, the warehouse, or an email address. Support never asks for them.

## Updates

New versions ship as checksummed releases with notes that list what changed. A business upgrades when it chooses
([delivery](delivery.md#deploying-to-a-business)); a security fix is announced to every pilot's support contact
the day it ships.

## Leaving

`make data ARGS="--out out/<business> offboard --tenant <business>"` (without `--out` if its data is in `out/` itself) deletes the business's data and writes a receipt to send to the
business ([runbook](runbook.md#10-offboard-a-business)). Revoke the keys it lists at each provider.
