# Copilot prompt changelog

Every prompt version is a file here (`<version>.md`: settings, a `---` line, then the prompt text real mode would
send) with its result on the golden set committed in [../results](../results). A test fails if a prompt file
changes without its result changing too (the result records the file's SHA-256), or if a version has no entry
here. To change a prompt, add a new version, run `make eval-results`, and commit the result with this entry.

The accepted version is `ACCEPTED` in [../__init__.py](../__init__.py). The CI gate compares its fresh run with
the accepted run, [../results/accepted.json](../results/accepted.json): it fails under an 85% pass rate or more
than 5 points below that run. `make eval-results` never touches `accepted.json`, so a change that makes the
copilot worse cannot lower its own bar; only `make eval-accept`, in a reviewed PR that accepts a new version,
rewrites it.

## copilot-v3 (accepted)

- Objections keep only the deals that score close to the best match (at least 75% of its score), so a deal
  lost for a different reason is no longer cited next to the right one.
- Found by the precision check added with golden v1: copilot-v2 cited a deal lost for another reason on 2
  cases (objection-024, objection-029).
- Golden v1: 94.4% (34 of 36). Misses: objection-035 and objection-036, the two "hard" objections worded with
  no word in common with any lost-deal source ("pricey", "priorities"); plain word matching cannot find them.

## copilot-v2

- Objections are answered from deals lost for the same reason in the account's own segment, not anywhere.
- Call prep starts with the engine lesson for the account's segment, when there is one.
- Up to 3 citations instead of 1.
- Golden v1: 88.9% (32 of 36). Misses: objection-024 and objection-029 (cites a deal lost for another reason)
  and the two hard objections. Blocked now: 5.6 points under the accepted run.

## copilot-v1

- First version: one citation, objections answered from any lost deal, no engine lessons.
- Golden v1: 55.6% (20 of 36). Fails every call prep in a segment with an engine lesson, and most objections
  (it cites a deal from another segment, or answers when the segment has no such loss).
