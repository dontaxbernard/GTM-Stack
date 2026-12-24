# How a change ships

What runs on a pull request, what runs on merge, what runs on a schedule, and how a business gets a new version.

## On every pull request

Each pull request uses the template in `.github/pull_request_template.md`. CodeRabbit reviews it first (its rules
are in `.coderabbit.yaml`; it comments, never approves), then an owner reviews it (`.github/CODEOWNERS`). It can
merge only when every check below is green.

| Check | Workflow | What fails it |
| --- | --- | --- |
| Lint, strict types, Bandit, pip-audit | `ci` | any finding; a pinned dependency with a known vulnerability |
| Tests on Python 3.11, 3.12, 3.13 | `ci` | any failure, or line + branch coverage under 100% |
| Each module's gate on sample data with planted problems | `ci` | a wrong answer against the answer key |
| Eval regression gate | `ci` | the accepted prompt falls below its committed result |
| Secret scan of the full history | `security` | any secret, in any commit |
| Code scanning (security-extended) | `codeql` | a new alert, shown on the pull request |
| The 8 standards in `CLAUDE.md`, and the standards canary | `ci` | a standard broken, or a planted violation not caught |
| PR body shape and banned wording; label trust | `standards` | a missing section, banned wording, a label from someone without write access |
| The audit, run as the schedule runs it | `standards` | the audit fails on this pull request |
| Audit freshness | `standards` | the audit workflow off, a red scheduled run with no green since, or no green run on main in 72 hours |

## On merge to main

1. `ci`, `security` and `codeql` run again on the merged commit.
2. When `ci` passes, `release` publishes that exact commit as a GitHub Release: a source archive and its
   SHA-256 in `SHA256SUMS`, tagged `v<version>+<commit date>.<commit>`. A commit that failed `ci` is never
   released. `security` and `codeql` run beside it and report on the same commit; a red one there is fixed in the
   next pull request. The release notes list the pull requests merged since the previous release. A re-run of
   the same commit publishes nothing new. When two merges land minutes apart, `ci`
   on the first is cancelled, so only the second is released.
3. `scorecard` scores the repository's supply-chain practices and publishes the result.

## On a schedule

| When (Pacific, winter) | Workflow | What it does |
| --- | --- | --- |
| Daily 06:17 | `audit` | Data-quality audit on fresh sample data, then pip-audit for advisories published since the pins |
| Mondays 06:41 | `security`, `scorecard` | Secret scan and supply-chain score |
| Mondays 07:23 | `codeql` | Code scanning with the newest queries |
| Mondays 06:00 | Dependabot | One grouped pull request each for Python packages and Actions, through the same checks |

A red scheduled `audit` opens an issue assigned to the code owner (or comments on the open one), so a failure
reaches a person even when GitHub's own failure email goes to another account. GitHub also emails the account
that last changed the schedule.

Every pull request also checks that the schedule is alive (`scripts/audit_freshness.py`): it warns when no audit on
`main` has gone green in 48 hours and fails at 72. A GitHub read is retried once, then the check fails; nothing is
cached. To clear a false alarm, run the audit by hand: Actions, audit, Run workflow. A pull request that fixes a
red audit carries the `fixes-audit` label and passes when its own audit run is green.

## The customer package

One zip for a business whose team doesn't use a terminal. They unzip it and open one file, *Install GTM Stack*. It needs
no GitHub, git or make. From a clean checkout of a released commit, with an engine checkout beside it:

```
make customer-package ENGINE=../gtm-platform
```

It writes `dist/GTM-Stack-setup-<version>.zip` and its SHA-256. The zip holds this commit without its tests and design
notes, and the engine at its pinned commit. Opening the file again, or a newer package's, updates.

What the installer does, in order, stopping with one plain sentence when something is wrong:

1. Checks the computer: Mac or Linux, and on a Mac that FileVault is on.
2. Checks the package against its SHA-256 list.
3. Finds Python 3.11 or newer. A Mac without one gets the python.org download page.
4. Asks for the business's name, the first time only.
5. Builds the new copy beside the old one, checks that it starts, then swaps it in. The old copy is kept as
   `~/gtm/gtm-stack.previous`.
6. Puts *GTM Stack* on the Desktop, which opens [the page](page.md).

Records and answers live in `~/gtm/gtm-stack-data`, which an update never touches. To go back a version, open the older
package's file. Offboarding clears the records ([runbook](runbook.md#10-offboard-a-business)); then delete `~/gtm/gtm-stack`,
`~/gtm/gtm-stack.previous` and the Desktop file.

Known limits:

- The package isn't signed with an Apple developer account, so a Mac asks for *Open Anyway* in System Settings the first
  time. `START HERE.txt` in the zip says how.
- Python isn't in the package, and its parts are downloaded from PyPI, each checked against its hash.
- It has been run on Linux, and with stand-ins for a Mac's own programs. It has not been run on a real Mac yet.
- What the page doesn't do, offboarding included, still takes typed commands, and those need make.

## Deploying to a business

GTM Stack runs where the business's data is: its own machine or server, with its own keys. For a business that uses the
page, use the package above. To install or upgrade from the repository, put a tag from the [Releases page](https://github.com/dontaxbernard/gtm-stack/releases), such as
`v0.1.0+20261201.abc1234`, in place of `TAG`:

```
git fetch --tags
git checkout TAG
make setup
make test
```

`make setup` installs hash-checked dependencies and the engine at its
pinned commit. `make test` is optional: the same gates, on this machine. A Mac with only Apple's Python needs a newer
one first ([how](runbook.md#get-python-git-and-make-on-a-mac)), then `make setup PYTHON=python3.13` here and in a
rollback.

Or download the archive from the release and check it first: `sha256sum -c SHA256SUMS`. To roll back, check out
the previous tag and run `make setup` again. Migrations only add, so an older version still reads the warehouse,
but it also lacks the newer version's checks: an older tag doesn't know about domain blocks or the sending pause.
`make setup` installs the GTM Engine from GitHub at its pinned commit.

Rehearsed on a clean machine (Dec 3, 2026): fresh clone, `make setup` and `make demo` in 20 seconds; rollback to
the previous release tag, `make setup` and `make demo` in 9 seconds; its archive passed `sha256sum -c SHA256SUMS`;
then forward again with every demo step correct.

Scheduled jobs on the business's side (the CRM import, `email-sync` before each sending run) run from the
business's scheduler (cron, launchd or its own CI) with secrets in that scheduler's secret store. This repository
is public, so its own Actions never read a business's real CRM or mailbox; the by-hand `crm-live-check` reads a
test CRM only.

## Secrets and supply chain

- Secrets live in the environment or the scheduler's secret store. Settings keep only a reference such as
  `env:GTM_ACME_SENDGRID_KEY`, and a value typed on the command line is refused.
- `.gitignore` keeps `.env`, keys and `out/` (real data) out of git; gitleaks checks every commit.
- `requirements.txt` pins every dependency with its hash (`pip install --require-hashes`). Every Action is pinned
  to a full commit, and each workflow starts read-only.
