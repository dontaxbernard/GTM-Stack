# Review of spec 11: findings and what changed

One fresh reviewer read the spec and the code and reproduced each defect against fakes.

| Severity | Finding | Resolution |
| --- | --- | --- |
| high | A reply recorded while the approval was open didn't stop the send | Checked again before each follow-up |
| high | A reply from the address without its +tag was missed | Both forms are matched |
| major | A reply was lost when one had been recorded earlier that day | Compared from the start of the day |
| major | A soft-bounced first email was followed up | A soft bounce ends the sequence |
| major | After a change of provider, the old mailbox's replies might not be checked | The sequence stops |
| minor | `--skip` of an account not due refused the run | Ignored |
