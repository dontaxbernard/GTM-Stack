# Bring your own enrichment

GTM Stack enriches companies with the business's own enrichment accounts, never a shared key. Today this is a
command-line tool (`make integrations ARGS="..."`, the command is `src/gtm_stack/cli/connect.py`); the hosted app will put
the same steps behind a toggle. Run `make setup` once first.

| Provider | What you need | What the test costs | What GTM Stack reads |
| --- | --- | --- | --- |
| Apollo (`apollo`) | an API key (from Apollo's settings, under API keys) | 1 company credit | headcount and funding stage, by domain |
| People Data Labs (`pdl`) | an API key (from the PDL dashboard) | 1 company credit | headcount and funding stage, by website |
| ZoomInfo (`zoominfo`), experimental | a GTM API access token | 1 company credit | headcount only, by website |
| Clay (`clay`), not live yet | the table's webhook URL and a receive secret | free (no call) | rows a Clay table sends in |

Only headcount and funding stage are kept, cached for 30 days per provider, so a company is paid for at most
once a month. People, emails and the provider's raw reply are never stored.

## Connect a provider

The examples use the business id `acme` (`--tenant acme`). Secrets for a business must live in variables
starting `GTM_<BUSINESS>_`, here `GTM_ACME_`, so one business can never point at another's key.

1. Put the key where GTM Stack runs, never on the command line. For a scheduled run, add it to the scheduler's
   secret store (in GitHub Actions: repository Settings > Secrets and variables > Actions). On your own
   machine, add `export GTM_ACME_APOLLO_KEY=...` to your shell profile (`~/.zshrc` on a Mac) and open a new
   terminal.
2. Connect it. Only the reference is saved, never the key:
   `make integrations ARGS="--tenant acme connect apollo --secret api_key=env:GTM_ACME_APOLLO_KEY --priority 10"`
3. Test it: `make integrations ARGS="--tenant acme test apollo"`. This makes one real lookup with your key
   (see the cost above). A failed test turns the provider off and says why, for example
   `HTTP 401 (check the key)`.
4. Turn it on: `make integrations ARGS="--tenant acme enable apollo"`. This only works after a passing test.
5. Try a company: `make integrations ARGS="--tenant acme enrich acme.example"`.

Running `connect` again with the same secrets and settings only changes the priority, so the provider stays on
and is not tested (or charged) again. Changing a secret or setting turns it off until it passes a new test.

| Provider | Secret names | Settings |
| --- | --- | --- |
| `apollo`, `pdl`, `zoominfo` | `api_key` (ZoomInfo: `access_token`) | `daily_limit` (default 200), `fill_gaps` (`on` or `off`; default `off`) |
| `clay` | `webhook_url`, `receive_secret` | none |

`make integrations ARGS="--tenant acme list"` shows every provider and its state.

## Cost controls

- Each paid provider makes at most `daily_limit` lookups a day (default 200), counted from its cache. Set it
  with `--setting daily_limit=500` when you connect.
- A paid lookup is never retried, so a timeout can't be billed twice.
- Once a provider returns a headcount, no other paid provider is asked about that company. A missing funding
  stage is filled only from what is already cached or came from Clay, unless a later provider has
  `fill_gaps=on`: that provider is then paid one lookup for the stage (its headcount is not used). It stays
  within its daily limit and is not retried, and if it can't answer the company keeps its headcount with stage
  "none". Turn it on with `--setting fill_gaps=on` when you connect; like any setting change, it needs a new
  test before the provider is on again.

## How the providers are combined

GTM Stack asks the enabled providers in priority order (lowest number first) and records which provider gave
each field. A company with no headcount from any provider counts as not found. If a provider is down, over its
daily limit or out of time, the next one is asked; if none could answer, the company is reported as
"unavailable", not "not found".

The enricher has the shapes outbound and inbound already take (outbound's enrichment lookup and inbound's enrichment
client), and inbound's time budget is respected: no new paid lookup starts once it is spent. The demo still
uses sample enrichment; real runs use it once they are pointed at the business's warehouse.

## Clay (not live yet)

Clay has no lookup API, so data moves in two directions, and both need pieces that are not live yet:

- **Clay to GTM Stack** needs a public address for Clay to post to, which the hosted app will serve. Then the
  Clay table gets an HTTP API column that posts each row as JSON with the header `X-GTM-Secret: <receive
  secret>`. GTM Stack keeps only the domain, headcount and funding stage, and drops every other column unread.
  Make the receive secret with `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
- **GTM Stack to Clay** sends account domains, and only the domains, to the table's webhook. It is a write, so
  each send waits for a person's approval, and it is not yet in the command line.

`test clay` checks the webhook address and the secret's length without calling Clay.

## ZoomInfo (experimental)

ZoomInfo access tokens expire, so a saved token works only until it does; the test then fails with HTTP 401.
ZoomInfo's own sign-in (not the OAuth refresh used for calendars) is not built yet.

## Calendars

Real calendar booking for inbound uses the same connect, test and turn-on steps: see [calendar.md](calendar.md).

## Email

Outbound email can go through the business's own Gmail, Outlook, SendGrid or Mailgun. It only previews until a
person turns on drafts or live sends: see [email.md](email.md).

## AI models

The copilot can use the business's own model (Claude, OpenAI, Gemini, Azure OpenAI or self-hosted). It adds one
step, `evaluate`, which must pass before the model can be turned on: see [llm.md](llm.md).

## Turn off or offboard

- `disable PROVIDER` stops using a provider and keeps its settings.
- `disconnect PROVIDER` turns it off, deletes the secret references and the provider's cached answers (and a
  model's eval results), and logs
  the step. Then revoke the key at the provider and delete the variable.

`make integrations ARGS="--tenant acme events"` shows every step in order and never shows a secret.
