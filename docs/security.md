# Security and data handling

For a business's security review: where GTM Stack runs, what it stores, how it is protected, and how it is built.

## Where it runs

GTM Stack runs on the business's own machine or private CI. There is no GTM Stack server or hosted service, so
the business's data never reaches the GTM Stack team. The exception is a pilot the GTM Stack team runs for the business
on its own computer: that computer then holds the copy of the CRM described below, so the pilot agreement must say so,
a data processing agreement is signed first, and `offboard` deletes the copy when the pilot ends. Outside calls go only to the providers the business connects
with its own keys: its CRM, and optionally its enrichment, calendar, email and AI providers. There are no
subprocessors beyond those.

## What it stores

| Data | Where | Form | Kept until |
| --- | --- | --- | --- |
| Accounts, deals, owners from the CRM | `out/crm/<crm>/`: the warehouse, the two review lists and the missed revenue list | As in the CRM | Replaced on each import; deleted at offboarding |
| CSV files the business imports | Wherever the business saved them | As exported, with names and addresses. GTM Stack reads them and never copies them; `out/crm/csv/import.json` keeps their paths and SHA-256, to read addresses again when a person sends | The business deletes them; `erase` and `offboard` don't reach them |
| CSV files given to the page (`make page`) | `out/page-files/<business>/` | As exported, with names and addresses | Erasing anyone, or offboarding, deletes all of them |
| Contact and lead email addresses | Warehouse | SHA-256 hash only, never the address | Erasure or offboarding |
| The first time each deal or lead was on the missed revenue list | Warehouse | Record id, stage, value, date; a lead's address as a SHA-256 hash | Erasure (a lead's) or offboarding |
| Leads' phone numbers and LinkedIn pages | Warehouse | SHA-256 hashes, to match people who asked not to be contacted | Replaced on each import; deleted at offboarding |
| Do-not-email list | Warehouse | SHA-256 hash | Kept after erasure, so the opt-out holds; deleted at offboarding |
| Email sends and events | Warehouse | Recipient as SHA-256 hash, status, time | Offboarding |
| LinkedIn notes and calls done by hand, and answers | Warehouse | Address hash, channel, what happened, time, test version; never the text, name or number | Erasure or offboarding |
| Monthly results pages | `out/results/<month>.html` | Company names, deal amounts and counts. No people | Deleted at offboarding |
| Slipping customers list and page | `out/slipping/` | Customers' names, amounts and dates from the invoices | Replaced on each run; erasing anyone, or offboarding (without `--db`), deletes it |
| Win-back list and page | `out/win-back/` | Customers' names and amounts, and the chosen contacts' names, numbers and addresses | Replaced on each run; erasing anyone, or offboarding, deletes it |
| Rep briefs | `out/inbound/<crm>/`, each run's files and the latest copies | Readable contact email and account context | Erase, offboard or remove after the approved retention period |
| Erasure markers | `out/erased.json` | SHA-256 address hashes | Retain while imports, retries or restores can replay contacts |
| Inbound submissions | Warehouse | Address hash, domain, topic; never the message text | Erasure or offboarding |
| Provider keys | The scheduler's secret store or Keychain | Never in GTM Stack; settings keep only a reference such as `env:GTM_ACME_APOLLO_KEY` | Revoked by the business |
| Keys of the regular check, where it is turned on | Mac: Keychain. Linux: `~/.config/gtm-stack/`, readable only by that user, not encrypted beyond the disk | The CRM key, which the CRM confirms can only read; the mailbox's key if a summary is emailed, which can send | Turned off, offboarded, or found able to write |
| The regular check's schedule, last result and exports | `out/regular-check/<business>/`, `out/regular-files/<business>/` | Counts and the addresses that get the summary; exports as the business saved them | Turned off (the schedule); erasing anyone (exports); offboarding (all) |
| Backups | `out/backups/` | Copies of the warehouse, with SHA-256 | Newest 14, or deleted at offboarding |
| Run health, receipts | `out/health/`, `out/receipts/` | Counts, names, hashes | The business's own policy |

`out/` is excluded from git. Hashed addresses can still be matched against a known address, so the warehouse is
treated as personal data.

## Controls

| Area | Control |
| --- | --- |
| Encryption in transit | The client refuses any non-HTTPS URL |
| Encryption at rest | **Required:** full-disk encryption on the host (FileVault, BitLocker or LUKS), and on wherever backups are copied |
| Least privilege | CRM connectors declare reads only, so a write is refused before it is sent. Tokens need read scopes only |
| Approvals | Every write to a CRM, calendar or mailbox waits for a person's yes. A CRM merge waits for the business's named manager, who signs with a passcode ([what that proves](designs/21-manager-approval.md#what-the-signature-proves)), after both records are saved to disk, and so does each field the cleanup corrects. Live sending is off by default |
| Secrets | Keys are never logged or accepted on the command line, and never stored except for the [regular check](regular-check.md#what-a-saved-key-means), whose CRM key is refused if it can write. gitleaks scans the full history on every PR |
| Privacy requests | `make data ARGS="erase ..."` removes one person and writes a receipt. `offboard` deletes a business's data and writes a receipt |
| Email compliance | Opt-out and postal address in every message, one-click unsubscribe header, suppression, automatic pause at 2% bounces or 0.1% complaints |
| AI | The business's own model must pass the golden set before it is turned on, and the approval expires after 30 days. It gets only the sources for the account asked about |
| The page (`make page`) | Listens on `127.0.0.1` only. A one-time link sets a cookie; every request must name this address and every button must be pressed on this page. No JavaScript, nothing loaded from elsewhere. Pasted keys stay in memory ([page](page.md#who-can-open-it)) |
| Audit trail | Every outside call is recorded (system, action, decision), with no payloads |
| Backups | Daily, checksummed; restore checks integrity first ([runbook](runbook.md#8-back-up-and-restore)) |

## How it is built

- Every change goes through a pull request with an owner's review, CodeRabbit, and required checks: tests on
  Python 3.11 to 3.13 at 100% line and branch coverage, CodeQL, Bandit, pip-audit and a secret scan.
- Each dependency is pinned by hash. Each GitHub Action is pinned to a commit. Dependabot proposes weekly updates,
  and OpenSSF Scorecard rates the supply chain.
- Each release is a commit that passed every check, with a SHA-256 to verify before installing.
- Vulnerabilities are reported privately ([SECURITY.md](../SECURITY.md)), with a reply within 7 days.

## Not yet in place

- No SOC 2 report and no outside penetration test yet.
- No single sign-on or role management: it is a command-line tool run by the business's own operator.
- A data processing agreement is signed per business.
