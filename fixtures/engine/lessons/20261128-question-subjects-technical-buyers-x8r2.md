---
schema_version: 1
id: les-20261128-question-subjects-technical-buyers-x8r2
title: Question subjects lift replies from technical buyers with an audit trigger
status: active
scope: segment
polarity: positive
channel: email
applies_to:
  verticals:
  - fintech
  personas:
  - VP Engineering
pattern_keys:
- subject_line.question
confidence: medium
validation_level: leading
evidence:
- client_ref: c-3f9a1b2e
  decision_id: dec-20261104-question-subjects-k2p9
  relative_lift: 0.66
  ci95_relative:
  - 0.05
  - 1.6
  delivered_per_arm: 1150
  confidence: medium
  provenance: api
- client_ref: c-7d20aa11
  decision_id: dec-20261101-question-subjects-r2d2
  relative_lift: 0.41
  ci95_relative:
  - 0.02
  - 0.9
  delivered_per_arm: 900
  confidence: medium
  provenance: api
effect_range_relative:
- 0.41
- 0.66
mechanism: When {{persona}} is mid-audit, a question about {{trigger_event}} reads as a peer check-in.
how_to_apply: Ask one specific question that names the trigger.
boundary: Weak for non-technical economic buyers.
efficacy:
  applications: 0
  wins_when_applied: 0
  baseline_win_rate: null
  status: unmeasured
first_promoted: '2026-11-28'
last_validated: '2026-11-28'
review_by: '2027-02-26'
supersedes: []
contradicted_by: []
released_in: null
---

