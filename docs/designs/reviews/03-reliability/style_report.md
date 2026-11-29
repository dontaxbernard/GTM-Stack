# Style report

Target: docs/designs/03-reliability.md (draft 1), full file.

No marketing words found; the main problem is terms used but never defined.

## Blocker
None.

## Major
1. Lines 3, 18: "Ponytail", "EGM", "GG5", "GG6", "fail-closed" undefined. Define them in "Words used here".
2. "touches", "AS_OF", "the engine", "the engine's existing bridge" undefined. Add glossary entries.
3. Lines 219 and 361: `plant(...)` in prose, `def plan(...)` in the interface. Use one name.
4. Line 103: "closes the shortcut noted in `gtm_guard.guarded`" assumes the reader knows that comment. Say what the gap was.
5. Line 232: "replay fails once more, then lands" reads as two replay runs. Spell out the attempts.
6. Lines 69, 235: one 404 is not an "outage". Reword Goal 5 and the page 8 row.
7. Lines 54-56: one sentence holds four ideas. Split it.
8. Lines 62-63: Goal 1 holds five ideas. Split it.
9. Line 269: unclear subject in "it stops and asks". Name who stops.

## Nit
10. Line 22: define "suite". 11. Line 47: expand GTM. 12. Line 74: "a future HTTP handler calls it".
13. Line 151: sentence has no subject. 14. Line 3: "fully" adds nothing. 15. Line 138: define "retries".
16. Line 284: move "the server must honour it" to section 1 step 4 as a `shortcut:` note.
