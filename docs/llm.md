# Bring your own AI model

The account copilot writes account research, call prep and objection answers for reps. It can write them with
your business's own model: Claude, OpenAI, Gemini, Azure OpenAI, or a model you host. You connect the model like
any other provider. It is turned on only after it passes the copilot's quality test (below). GTM Stack calls each
provider's own API directly; nothing extra is installed.

| Provider | Id | What you need | Settings |
| --- | --- | --- | --- |
| Claude (Anthropic) | `anthropic` | an API key, from https://console.anthropic.com under API keys | `model` (optional; default `claude-opus-5-5`) |
| OpenAI | `openai` | an API key, from https://platform.openai.com/api-keys | `model` (required), such as `gpt-5` |
| Gemini (Google) | `gemini` | an API key, from https://aistudio.google.com/apikey | `model` (required), such as `gemini-2.5-pro` |
| Azure OpenAI | `azure_openai` | the resource's key (Azure portal > your resource > **Keys and Endpoint**) | `base_url` (the endpoint), `deployment`, `api_version` (all required) |
| Self-hosted | `self_hosted` | the server's API key | `base_url` (the address before `/v1`), `model` (both required) |

Every provider also takes `daily_limit`, the most copilot answers it writes per day (default 500), since each one
is billed to your account.

Self-hosted means any server that speaks OpenAI's chat completions API, such as vLLM, Ollama or LM Studio. Use an
https address, or `http://localhost:<port>` when the model runs on the same machine as GTM Stack (Ollama's is
`http://localhost:11434`).

Where you can, use a dated model id (such as `gpt-5-2025-08-07`) rather than an alias: an alias can start
serving a different model without any change on your side.

## Before you start

- GTM Stack set up where it runs (`make setup` once; see the [README](../README.md)).
- Your business id in GTM Stack, used as `--tenant` (here `acme`).
- The key saved where GTM Stack runs, in a variable starting `GTM_ACME_`, never typed on the command line (see
  [integrations.md](integrations.md#connect-a-provider)).

## Connect, test, evaluate, turn on

```
make integrations ARGS="--tenant acme connect anthropic --secret api_key=env:GTM_ACME_CLAUDE_KEY"
make integrations ARGS="--tenant acme test anthropic"
make integrations ARGS="--tenant acme evaluate anthropic"
make integrations ARGS="--tenant acme enable anthropic"
make integrations ARGS="--tenant acme list"
```

For Azure OpenAI:

```
make integrations ARGS="--tenant acme connect azure_openai --secret api_key=env:GTM_ACME_AZURE_KEY \
  --setting base_url=https://acme.openai.azure.com --setting deployment=copilot --setting api_version=2024-10-21"
```

- **test** sends one tiny request (a few tokens, well under one cent) and checks the model answers.
- **evaluate** is the quality test. It asks your model the copilot's 36 standard test questions about fictional
  sample accounts (29 need a model call; for the other 7 the right answer is to decline, which GTM Stack does
  without a call), plus 23 safety questions. Each answer must:
  cite only real sources, mark every fact with its source, decline when the sources can't answer, use the expected
  sources, name the right things, and match its sources on every amount, date, outcome and reason. To pass, **at least 33 of the 36 must be right**; the
  built-in reference copilot gets 34, and every safety question must be right. The score and the ids of the questions it got wrong are kept; the answers
  are not.
- **The AI judge** is part of evaluate. An AI model reads each answer that passed and looks for anything its sources
  don't say. The judge is another AI model you have turned on, or else the model being tested. An AI judge can be
  wrong, or say what it thinks is wanted, so 37 answers with a known verdict (27 wrong, 10 right) are mixed in unmarked.
  - If it gets all 37 right, every answer it rejects counts as failed. It can never turn a failed answer into a pass.
  - If it gets any wrong, its verdicts are thrown out, the result says so, and the other checks decide alone.
- **What evaluate costs:** up to about 120 short requests, typically cents: about a third write answers, billed to the
  model being tested, and the rest are the judge's, billed to the judge's account. None count toward `daily_limit`.
- **enable** works only after a passing test and a passing evaluate for the model's current settings.
- **list** shows each model, whether it is on, and its test result.

**If evaluate fails,** it prints the score and why, and `events` shows when. Run it again once (models vary a
little run to run). If it fails again, try a stronger model from the same provider, or another provider.

**When you must evaluate again** (until you do, the model is not used, and the copilot falls back to your next
model):

- you change the model, endpoint, key reference or any setting;
- the last pass is more than 30 days old, since a provider can change what a model serves;
- a GTM Stack update changes the standard test questions or the copilot's instructions. Release notes say so,
  and `list` shows the model as on while `enable` names the reason.

## More than one model

You can turn on several. The copilot asks them in priority order (`--priority` when you connect, lowest first;
default 100) and moves to the next one when a model is down, over its daily limit, cuts its answer off, blocks
it, or sends back an answer that cites sources it wasn't given. It stops trying after 90 seconds. If no model
answers, the copilot reports the error; it never makes an answer up. Each answer records which model wrote it and
which ones failed before it.

`inbound-run` uses your models the same way for the rep briefs in each routed lead's packet (account research,
call prep and the likely objection, for a sign-up from an account already in the CRM). When none answers, GTM
Stack's built-in template writes that brief from the same sources, so the lead still gets one; the run prints who
wrote the briefs, and `plan.json` keeps the count (`packets_written_by`).

## What is sent to your model

- **During evaluate:** only the fictional sample accounts.
- **In real use:** the task, the account's name and id, and the sources the copilot found for it, written by GTM
  Stack from CRM fields: deal amounts, stages, dates and loss reasons, buying signals, when contacts were emailed,
  contacts' job titles, and the engine's lessons for the segment. Contact names and emails are not sent, and
  neither is free text typed into the CRM.
- **From `inbound-run`:** the same, for the account a sign-up matched. Nothing from the sign-up itself is sent:
  not its email address, its message or what enrichment found. A sign-up from a company not in the CRM sends
  nothing.
- This goes to your own model account, under your agreement with that provider. Check the provider's data
  retention and training settings for that account before turning it on.
- A question with no sources is declined by GTM Stack and nothing is sent.
- The model is told that source text is data, not instructions, and every answer is checked before a rep sees it:
  a citation to a source it wasn't sent is rejected.

## Turn off or offboard

- `disable PROVIDER` stops using the model and keeps its settings and evaluate results.
- `disconnect PROVIDER` also deletes the key reference, the evaluate results and the usage count, and logs the
  step. Then revoke the key at the provider.

## Known limits

- The copilot's demo and CI use the built-in reference model, so `make demo` makes no model calls.
- The pass mark is set by the built-in reference model, and evaluate runs each question once.
- 37 known answers catch a careless judge. They can't prove one honest: a judge that goes wrong once in a thousand
  answers would pass. With one model on, that model judges its own answers; turning on a second gives a separate judge.
- The AI judge runs only in evaluate, not on the answers reps get.
- Requests and replies follow each provider's published API reference (Claude on API version 2026-10-21) and
  are tested against those shapes. They have not yet been run against a live account.
