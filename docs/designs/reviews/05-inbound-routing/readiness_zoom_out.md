# EGM readiness zoom out review: Build 5 spec draft 1

I found no blockers. The demo run passed (exit 0, "all steps gave the expected answer"), and `tests/test_inbound.py` passes at 100% line and branch coverage on Python 3.13. On 3.11 and 3.12 I only parsed the files with 3.11 grammar (inbound.py, test_inbound.py, demo.py); I did not run the tests there. Every number in the README matches the run except the copilot-answer count. Outputs are in /tmp/claude-0/egm5/out-ready/.

## Implementation readiness

**1. Major: the "352 copilot answers" claim is inflated.** Scope: README Results bullet 3, `scripts/demo.py` step_inbound (the `answers` list).
- `answers` keeps every packet part that is not None.
- Each of the 19 new-account packets carries an objection placeholder, `{"likely": "price", "answer": None}`. That is not copilot output, yet it is counted and "grounded-checked" (it passes because it has no citations).
- The 2 refused briefs are also counted as answers.
- Real copilot answers: 333 (111 known-account packets × 3), of which 331 are answered.
- Recommendation: count only parts where `answer` is not None. Report "331 answers (2 refused) in 111 known-account packets; 19 new-account packets are partial". Pin that line in `INBOUND_LINES`; the packets line is the only one the test does not assert.

**2. Major: "every citation real" is true by construction.** Scope: README Results, spec Verification ("every packet answer passes the copilot's grounded check").
- Build 4's own comment in `copilot.grounded_check` says this check cannot fail on MockModel.
- Presented here as a result, it is only a property of the mock.
- Recommendation: drop it from Results, or reword it as "packets reuse Build 4's grounded copilot unchanged".

**3. Major: spec and README define routing latency differently, and both miss the final rep.** Scope: spec Latency budget, README metric table, `inbound.process`.
- The spec reads `route_s` "after enrichment and scoring". The README says "received to rep chosen".
- For the 7 leads moved off the down sdr-04 calendar, the rep actually changes later, at about 0.9 s. Their `route_s` still says 0.35 s.
- Recommendation: record `route_s` once the rep is final (after the calendar loop), or define the metric as "received to qualified". Use the same wording in both docs.

**4. Nit: the budget gate's practical effect is unstated.** Scope: spec Latency budget.
- Each worst case is 5 s against a 6 s budget. So after any failed or timed-out enrichment (4.25 s), no calendar call can ever run.
- After one SDR calendar fails (0.9 s), only one more calendar try fits.
- A maintainer tuning attempts or timeout will trip on this. Recommendation: state it in one line, e.g. "one failed outside call uses the slack; the rest fall back".

**5. Nit: stray output file.** Scope: README Outputs, `demo._inbound`.
- The no-budget comparison run writes `out/inbound_dlq-True-True.json`, which the README does not list.
- Recommendation: write it to a temp path, or list it.

**6. Nit: sample-only setting in production code.** Scope: `inbound.process`.
- `validate_email(..., test_environment=True)` accepts reserved `.test` domains on the real path.
- Recommendation: make it a parameter that only the sample sets.

**7. Nit: reuse.** Scope: `inbound.score`, `_enrich`.
- The fit and timing rules (50 to 1,000 headcount, Series A/B) copy `outbound.score` rather than calling it.
- `_enrich` imports the private `outbound._valid_company`.
- Two copies of the scoring rule will drift. Recommendation: expose one shared fit/timing helper from outbound.

**8. Nit: one-hop merge lookup.** Scope: spec stage 7.
- The spec says "following `merged_into`", but the code follows only one hop.
- Recommendation: say "one hop" in the spec, or loop.

**9. Nit (CI risk, low): the real engine instead of the stub.**
- Nothing in inbound imports `gtm`; lessons come from repo fixtures through Build 4's `read_sources`.
- If the real engine's schema check rejects a fixture lesson, call-prep text changes. No pinned line depends on it, because the packets line is unpinned, which is also a gap (see item 1).

## Zoom out

**1. Major: the primary metric mostly restates the mock timings.** Scope: README metric table, spec Primary metric.
- p50 routing 0.35 s is exactly `MockEnrichment.LATENCY`. p50 context 0.5 s is 0.35 + 0.15 (one enrichment call plus one calendar call). p95 routing equals p50.
- The max of 4.25 s is the configured timeout path (2 × 2 s + 0.25 s backoff).
- "Every lead inside budget" is guaranteed by the gate, since mock worst cases are exact.
- The real result is the guarantee plus its cost: a hung lookup is bounded at 4.25 s, and 2 leads lose their slot. The no-budget run (43.65 s) shows that well.
- Recommendation: lead with "worst case bounded at 4.25 s under planted outages vs 43.65 s without the budget, 2 slots lost". Keep p50/p95 as one line, labelled as the sum of fixed mock latencies.

**2. Major: the "before" baseline differs between the docs.** Scope: spec Primary metric, README.
- The spec says "Before this build: no packet, no routing". That is no number at all.
- The README's comparison is the same pipeline with Build 3's batch retry settings and no budget, which is a counterfactual, not "before".
- Recommendation: pick one. The no-budget counterfactual is honest and measurable; call it "without the budget" in both docs and drop the spec's "Before" sentence.

**3. Major: the context packet leaves out what the buyer actually wrote.** Scope: spec Context packet, `inbound._packet`.
- The packet carries only a 4-way `topic`. The message is reduced to a keyword and discarded, so the rep starts the call without the buyer's own words, the most useful item in the packet.
- For new accounts (19 of 130, 15%), the packet is two enrichment fields plus the warehouse-wide loss reason.
- The "likely objection" is `price` for 87 of 130 leads. Its answer cites other companies' lost deals (disclosed as a known limit).
- Recommendation: include the message text in the in-memory packet handed to the rep, keeping it out of `inbound_leads`. Or name its absence as a known limit and the reason for it.

**4. Nit: unsupported README claim.** Scope: README "How this connects to the GTM Engine".
- "Inbound outcomes join engine campaigns through the account's `segment_id`": `inbound_leads` has no `segment_id`, and nothing builds or tests that join.
- Recommendation: cut it, or say "via `accounts.segment_id`" if that is the intended path.

**5. Nit: README known limits are missing two from the spec.**
- The per-address duplicate rule (two people at one company are two leads).
- The 6 s budget being hand-picked.

**6. Nit: the brief's "email" intake is a channel label only.**
- There is no raw-email parsing; the email channel uses the same six form fields.
- Recommendation: one Known-limits line, e.g. "email arrives pre-parsed into form fields".

**7. Nit: style.**
- The spec header ("Status: draft 1. Governed by Ponytail…") is process narration under the owner's rule. It is the convention in docs 01 to 04, so leave it or remove it in all of them together.
- The README is otherwise concise and on-objective. The brief's links (warehouse, Client spine, copilot) are all real and exercised.
