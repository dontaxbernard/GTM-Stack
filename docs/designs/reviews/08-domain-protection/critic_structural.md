# EGM structural review: spec 08 draft 1

Structural, REVIEW: docs/designs/08-domain-protection.md against the layout of specs 05 and 06.

Heading map: H1 (line 1); H2 Objective (3), Gaps on main (8), Design (17), Not in scope (41), Tests (46). No H3.
Specs 05 and 06 use: Problem, Primary metric, Goals, Non-goals, Design, Known limits (05 adds Verification).

**1. Major. Required sections are missing or renamed**
- Scope: whole document.
- Discrepancy: no `Primary metric` (the objective says "measure what sending does" but names no number), no
  `Goals`, no `Known limits`. "Objective", "Gaps on main" and "Not in scope" replace Problem and Non-goals.
  Known limits exist in code and docs but not here: the 10,000-entry list cap (health.py:35-36), manual-only
  soft bounces, the UTC-day reset, per-provider pauses.
- Fix: rename to Problem / Non-goals, add Primary metric (for example 7-day hard-bounce and complaint rates) and
  Known limits.

**2. Major. Two unrelated features share one Design section with no sub-headings**
- Scope: lines 17-39.
- Discrepancy: domain protection is a numbered list; the release workflow is one paragraph after it (38-39),
  with no heading. A reader cannot link to either. CODEOWNERS and the PR template (gap at line 15) appear in no
  Design item at all.
- Fix: split into `### Domain protection` and `### Release on merge` (with CODEOWNERS and the PR template), or
  two specs.

**3. Major. Broken Markdown: line 28 renders as a block quote**
- Scope: lines 27-28.
- Discrepancy: the continuation line starts with `> 0.1%`. Inside the list item a `>` at the content indent
  opens a block quote, so the threshold renders as a quoted fragment "0.1%. Under 50 sends: ...".
- Fix: reflow so no line starts with `>`, or write "more than 0.1%".

**4. Minor. Title and numbering differ from the series**
- Scope: line 1.
- Discrepancy: "08. ..." where the others use "Build N: ..." or a plain title; the file is 08 while 007 is only
  "reserved" (line 35), which is stated in the Storage item rather than near the title.
- Fix: use the series' title form; move the numbering note to Known limits.

**5. Minor. Terms used before they are defined**
- Scope: lines 21-33.
- Discrepancy: `email-event` (line 33) and the `email-sync`, `block-domain` and `resume` commands are never
  listed; `cleared`, "suppress" and "declared reads" are used without definition.
- Fix: add a short command table (command, what it does), as docs/email.md has.

**6. Minor. Tests section lists cases but no file**
- Scope: lines 46-50.
- Discrepancy: no test file names (tests/email_sending/test_mail_health.py, tests/repo/test_delivery.py).
- Fix: name the files, as spec 01 does under "Tests (`tests/...`)".

**7. Nit. No link to this review**
- Scope: end of document.
- Fix: add an "EGM review" line linking `reviews/08-domain-protection/`.
