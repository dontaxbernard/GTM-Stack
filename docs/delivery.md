# How a change ships

What runs on a pull request, what runs on merge, what runs on a schedule, and how a business gets a new version.

## On every pull request

Each pull request uses the template in `.github/pull_request_template.md` and needs an owner's review
(`.github/CODEOWNERS`). It can merge only when every check below is green.

| Check | Workflow | What fails it |
| --- | --- | --- |
| Lint, strict types, Bandit, pip-audit | `ci` | any finding; a pinned dependency with a known vulnerability |
| Tests on Python 3.11, 3.12, 3.13 | `ci` | any failure, or line + branch coverage under 100% |
| Each module's gate on sample data with planted problems | `ci` | a wrong answer against the answer key |
| Eval regression gate | `ci` | the accepted prompt falls below its committed result |
| Secret scan of the full history | `security` | any secret, in any commit |
| Code scanning (security-extended) | `codeql` | a new alert, shown on the pull request |

## On merge to main

1. `ci`, `security` and `codeql` run again on the merged commit.
2. When `ci` passes, `release` publishes that exact commit as a GitHub Release: a source archive and its
   SHA-256 in `SHA256SUMS`, tagged `v<version>+<date>.<commit>`. A commit that failed a gate is never released.
3. `scorecard` scores the repository's supply-chain practices and publishes the result.

## On a schedule

| When (Pacific, winter) | Workflow | What it does |
| --- | --- | --- |
| Daily 06:17 | `audit` | Data-quality audit on fresh sample data, then pip-audit for advisories published since the pins |
| Mondays 06:41 | `security`, `scorecard` | Secret scan and supply-chain score |
| Mondays 07:23 | `codeql` | Code scanning with the newest queries |

A red scheduled run emails the repository owner.

## Deploying to a business

GTM Stack runs where the business's data is: its own machine or server, with its own keys. To install or
upgrade:

```
git fetch --tags
git checkout v0.1.0+20261201.abc1234     # a tag from the Releases page
make setup                               # hash-checked dependencies, the engine at its pinned commit
make test                                # optional: the same gates, on this machine
```

Or download the archive from the release and check it first: `sha256sum -c SHA256SUMS`. To roll back, check out
the previous tag and run `make setup` again; warehouse migrations only add, so an older version still reads it.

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
