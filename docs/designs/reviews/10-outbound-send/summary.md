# Review of spec 10: findings and what changed

Five fresh reviewers read the spec and the code: defect hunting, design, a non-engineer following the docs, vendor API
checks, and simplicity with test mutations. Each defect was reproduced against fakes or checked in the code.

| Severity | Finding | Resolution |
| --- | --- | --- |
| high | A plan wasn't tied to a business: another tenant could send it again, past the first one's opt-outs | The plan carries its tenant; a mismatch is refused |
| high | An address holding an encoded word (`=?...?=`) was shown as is but sent to the decoded address | Refused as a bad address, on every send path |
| major | A missing HubSpot opt-out read as "not opted out" | Anything but null, true or false refuses the run |
| major | An email cut off mid-call was missing from the record; a reply that isn't JSON crashed the batch | Recorded as unknown before the call; such a reply is unknown |
| major | A line separator in a company name crashed the batch after the yes | The message is built during the checks, and the lead left out |
| major | `Mailer.enroll` was an unused second send path without the CRM opt-out or 30-day checks | Removed |
| minor | HTTP 400 can be about the account | Two refusals in a row stop the batch |
| minor | Low account ids beat high scores when the limit is short | Best score first |
| minor | One bad email meant naming every other account | `--skip` |
| minor | Sign-in and token errors lost their reason; Ctrl-D gave a traceback | The reason is shown; Ctrl-D is a no |
| minor | Docs left out the business id for planning, `email-sync` and the Salesforce opt-out field | Added |
| minor | Tests didn't prove the company limit, the 30 days, Salesforce end to end or 100-id queries | Added |
