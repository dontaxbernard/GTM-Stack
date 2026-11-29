# Style report

Target: docs/designs/04-copilot-evals.md (draft 1), whole file.

## Blocker
None.

## Major
1. Terms the owner will not know are used without a plain explanation: GTM, CRM, CI, LLM, SDK, BM25, ISO week, SHA-256, JSON lines, schema, "seat", ruff, mypy, bandit, "line and branch coverage". Define each once in "Words used here" in one plain sentence (for example "BM25: a standard word-matching score that ranks texts by how many rare words they share with the question").
2. CALIBRATE. The title ("AI-native"), the Problem ("A copilot can do that in seconds") and the Primary metric read as if an AI is being evaluated, but no AI runs and the numbers measure retrieval rules and prompt settings (line 236 says so). State this in the opening paragraph and in Primary metric, drop "AI-native", and label the drift result "on simulated traffic".
3. CALIBRATE. "Without the harness, that 39-point drop ships unnoticed; with it, CI goes red" (lines 57-58) claims an outcome nobody observed. Replace with what was run: "putting back copilot-v1 makes `make eval` fail at the gate".
4. CALIBRATE. "The checks agree with a person's labels on 12 of 12" (line 60) hides that the labels are the spec author's own, on fictional write-ups built to test the checks. Say who wrote the labels. In the same line, "The engine's own committed lesson meets all three rules" should say "the three rules as the brief states them", since line 218 says the engine's real rules were not read.
5. CALIBRATE. Goal 5 lists judge score as a drift metric, but line 179 says MockJudge gives every answer the same score, so it can never drift. Mark judge score in Goal 5 as fixed until a real judge is approved, or drop it from the list.
6. CALIBRATE. "So a retrieval bug cannot label itself correct" (line 156) is stronger than the evidence; line 239 admits the rules can share a blind spot with the copilot. Change "cannot" to "is unlikely to", and point to the hand-picked hard cases.

## Nit
7. "Source" and "document" are used for the same thing (line 23 and on, for example line 172). Pick one word and use it everywhere.
8. Words entries for Golden set, Gate and Drift start from function names (`eval_harness.load_golden`). Start each with the plain meaning and put the function name after it.
9. "The accepted version is the one in production" (line 29): nothing is in production. Say "the one the copilot uses by default and the gate checks".
10. "Shaped to evaluate the company-supplied AI's answers" (line 9) is vague. Say "accepts a file of its exported answers (section 10)".
11. "So one bad lesson file refuses them all" (line 109): "refuses" is the wrong verb. Write "one bad lesson file stops all lessons from being read".
12. "Nothing of its own means nothing is retrieved" (line 128) is hard to parse. Write "If the account has no open deals, touches or contacts, nothing is retrieved".
13. "A few stop words" (line 129) is vague. Give the count or list them.
14. CALIBRATE. "A failed case always comes from retrieval or the prompt's settings" (line 141) leaves out a wrong label. Add "or the label".
15. CALIBRATE. "Byte-identical on every Python version" (line 186) is untested beyond CI. Name the versions CI runs.
16. "A relative change on a small rate is noise" (line 202): the problem is exaggeration, not noise. Write "makes a small change look large".
17. "Rightly refuses" (line 198) is a judgement word. Write "refuses them, as designed".
18. CALIBRATE. "Checked on five seeds" (line 256) gives no command or test name. Name the test or command that shows it.
19. "Goes straight into a customer call" and "Nobody notices until a rep repeats a wrong answer" (lines 43-45) are dramatic and repeat each other. Keep one sentence.
20. "Each would add a hosted service for a few hundred lines of Python" (line 245) is vague. Name the tools and the line count of the code they would replace.
