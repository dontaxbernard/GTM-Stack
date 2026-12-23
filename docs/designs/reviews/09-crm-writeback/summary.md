# EGM review of spec 09: findings and what changed

Two fresh reviewers (design critic; implementation readiness with codebase details) read draft 1 of
docs/designs/09-crm-writeback.md and the code at b9d7cae. No code was changed by the review.

| Severity | Finding | Resolution in draft 2 |
| --- | --- | --- |
| blocker | Nothing tied a live run to the preview a person saw; a rebuilt plan could send values nobody saw | Apply sends only a stored preview's rows (`crm_writes`), once, within 24 hours, under the same settings digest |
| blocker | The approver sees only an `Action`, so "only this run's batches" was unenforceable | `approver(ops, budget)`: only the run's update operations, at most one call per planned batch; bodies are built only from journaled rows |
| blocker | No CRM account identity: reconnecting to another portal could undo into the wrong one | Each run stores the account (HubSpot portal id, Salesforce org host); apply and undo refuse a different one |
| blocker | `integrations.kind` CHECK rejects a new kind | Migration 010 rebuilds `integrations` with `crm_write` |
| major | Timeouts and exhausted retries have an unknown outcome | Rows stay `sending`, the run stops; undo settles them by reading the CRM |
| major | Re-read once per run left a long overwrite window | Re-read before each batch |
| major | Owner writes set off workflows that undo can't reverse | Known limit, printed before every apply |
| major | One `yes` for up to 10,000 writes; a pipe could say yes | Cap 1,000 (default 100); type `yes <count>`; refused unless stdin is a terminal; approver's user name stored |
| major | Two runs at once could journal the wrong `before` | File lock per tenant and CRM |
| major | Owner ids unchecked | Owner values checked against active HubSpot owners / Salesforce users |
| major | Text comparison wrong for Salesforce's typed JSON | One canonical form per field type, from the schema |
| major | Conflicting duplicates undefined | A conflict refuses the preview; identical duplicates merge |
| major | Operation names not literal for the detector; `writes.toml` counts | Every operation written out; 4 writes and 3 POST reads listed; counts updated |
| major | Module rules, registry and `connections()` breaking on an unloaded kind | Layer and pairs added; `connections()` filters by kind first; `connect.py` imports the providers |
| major | System-field rule contradicted the owner examples; contact filter too narrow | Explicit record-keeping list; contact words widened; schema types checked too |
| major | Which database, status set, whole-batch 400 | `out/warehouse.db`; one CHECKed status set; a whole-batch refusal marks the batch `failed` and stops |
| minor | describeGlobal has no fields; HubSpot read-only rule | Per-object describe; `readOnlyValue` and `calculated` |
| minor | `mode` setting forced a reconnect | Removed: preview is the command, live is `--apply` |
| minor | Formula injection, control characters | Refused for text values |
| minor | Disable as a kill switch | Checked before every batch |
| minor | Journal at disconnect, erase-one-person | Kept at disconnect; erase limit documented |

## Council (before the pull request)

Five advisors, five anonymous peer reviews and a chairman (transcript kept with the project's files). All five
reviewers confirmed the same code defects, now fixed with tests: a lead with no score was written as a clear, and
a mix of missing and numeric scores crashed; turning write-back off, or narrowing the allow-list, blocked undo;
a round-robin owner could replace a rep's own; a lead with no account id became record "None"; two owners for
one account were silently resolved. Owners are now only given, never replaced or cleared. Added to Known limits:
a pseudo-terminal can type the yes, reply shapes are unverified until the live run, use a least-privilege
integration user, and journal retention.
