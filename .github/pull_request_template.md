## Objective

<!-- The business problem this change solves, in one or two sentences. -->

## What shipped

-

## Results

<!-- Numbers from this change. Say which are sample data and which are live. -->

## Verified

- [ ] `make test` passes (lint, types, Bandit, pip-audit, 100% line and branch coverage with refusal-path tests)
- [ ] `make demo` passes
- [ ] No real company data, no plain contact emails (hashes only), no secrets
- [ ] The standards in `CLAUDE.md` pass (`python scripts/standards.py`); a raised no-cover count has the
      `pragma-change` label and a `Pragma change: <reason>` line

## Known limits

-

## Safety

- [ ] No new live email sends, CRM writes or paid lookups without a person's yes
- [ ] No new tool, library, service or GitHub App without the owner's approval
