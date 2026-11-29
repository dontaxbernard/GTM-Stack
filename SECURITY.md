# Security policy

## Reporting a vulnerability

Report it privately through GitHub's private vulnerability reporting:
https://github.com/dontaxbernard/GTM-Stack/security/advisories/new (or the repo's **Security** tab, then
**Report a vulnerability**). Please don't open a public issue or disclose the vulnerability before a fix ships. You
should get a reply within 7 days.

## Scope

The repo ships with generated sample data and mock connectors; it holds no real customer data or credentials.
Reports about the code, the CI workflows or the pinned dependencies are all in scope.

## What runs on every change

gitleaks (full history), CodeQL, Bandit and pip-audit on every pull request; OpenSSF Scorecard and the dependency
audit on a schedule. Every GitHub Action is pinned to a commit SHA and every Python dependency to a hash.
