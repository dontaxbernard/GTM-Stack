# CRM write-back: scores, owners and enrichment into the business's own CRM, gated

Status: draft 3, after design review ([what changed](reviews/09-crm-writeback/summary.md)) and council. Builds on
[06 CRM connectors](06-crm-connectors.md) and [07 CRM sync](07-crm-sync.md).

## Problem

GTM Stack reads the CRM and works out a score, an owner and enrichment for each account, but the reps live in the
CRM, and today those answers stay in `out/`. A business wants them written back to its own CRM fields. A write to
a real CRM can't be taken back by deleting a file, so it has to be off until the business turns it on, previewed,
limited to fields the business names, applied once, logged, and undoable.

**Internal customer:** RevOps, who chooses the fields, runs the preview, and says yes.

## Primary metric

**No surprise writes:** every value that reaches the CRM is a row of a stored preview that a person approved by
typing its size, lands in a field the business allowed, on the CRM account the preview read, and can be put back.
A preview sends nothing, an applied preview can't be applied again, and a value someone changed after the preview
is left alone.

## Goals

1. Per business (tenant), a write-back connection for HubSpot or Salesforce through `connections` (new kind
   `crm_write`): connect, test, enable, disable, disconnect. **Off until enabled**; enable needs a passing test.
   Disable is a kill switch: it is checked again before every batch of a write. Undo still works while it is off
   (it needs only a passing test), because turning write-back off is the first move after a bad run.
2. Setting `fields` is the **allow-list**, per warehouse object (`accounts`, `contacts`, `opportunities`):
   `accounts:gtm_score,hubspot_owner_id;contacts:gtm_lead_score`. Connect refuses an empty list, a contact-detail
   name (containing, in any case, `email`, `phone`, `mobile`, `fax`, `linkedin`, `address`, `street`, `zip` or
   `postal`) and the CRM's record-keeping fields (`hs_object_id`, `createdate`, `lastmodifieddate`,
   `hs_lastmodifieddate`, `Id`, `CreatedDate`, `LastModifiedDate`, `SystemModstamp`, `IsDeleted`).
3. The **schema check** runs in the test and again in every preview and apply: each listed field must exist, be
   writable (HubSpot: not `modificationMetadata.readOnlyValue`, not `calculated`; Salesforce: `updateable`, not
   `calculated`) and not be a contact-detail type (HubSpot `fieldType` `phonenumber`; Salesforce `email`, `phone`,
   `address`). Its type and options drive value checks.
4. **Preview** (`make crm-writeback`): read the changes, refuse the whole preview on a conflict (one record and
   field given two values), drop and count changes off the allow-list or with a bad id or value, read each
   record's current values and owners, and store a **planned** row only where the value really changes. A value
   already in the CRM is `unchanged`, a record the CRM no longer has `not_found` (counts, no row). Nothing is
   sent. More than `max_records` planned fields (default 100, at most 1,000) refuses the preview whole.
5. **Apply** (`--apply <run>`) sends only that preview's stored rows, never a rebuilt plan, and refuses when the
   run is another tenant's or CRM's, is older than 24 hours, was already applied, had any dropped change, when
   the connection's settings changed since (digest), or when the CRM account differs (HubSpot portal id,
   Salesforce org host). Before each batch it re-reads the batch's records; a field whose value moved since the
   preview is `skipped_changed` and left alone.
6. **Approval.** The CLI prints counts per object and field, how many values are cleared, and the first 20 rows as
   `record field: before -> after`, then asks for the number of fields: `Type yes 42 to write 42 fields`. It
   refuses when stdin is not a terminal, so a pipe can't say yes. The guard asks the approver for every batch
   (GG6); the approver says yes only to this run's update operation, at most once per planned batch. The run
   stores who approved (the computer's user name) and when.
7. **Journal before send.** A batch's rows become `sending` before the call and `written` or `failed` from the
   CRM's per-record answer. A whole-batch refusal (HubSpot 400, any 401 or 403) marks the batch `failed` and stops
   the run. A timeout or retries running out leave the rows `sending` and stop the run: whether they landed is
   unknown, and undo settles it.
8. **Undo** (`--undo <run>`) is a new preview: for each `written` or `sending` row, even of a field since taken off
   the allow-list, put `before` back where the CRM still holds `after` (a field a person changed since, or a `sending` row that never landed, is counted and left).
   It is applied like any other run, so it is approved, journaled and itself undoable. The run's rows become
   `undone` once the undo run is applied.
9. **Sources.** `--changes changes.json` or `--from-outbound out/outbound/<crm>/plan.json`. From outbound: each
   account's highest lead score into `score_field`, and, only when GTM Stack picked the owner (`round_robin`),
   that owner into `owner_field` (the `<crm>:owner:` prefix removed, checked to be an active owner or user).
   Both settings must also be on the allow-list, and the plan's `crm` must match. A lead with no score is
   skipped (never written as a clear); a lead with no account id of this CRM, or two different owners for one
   account, refuses the preview.
10. **Owners are only given, never taken away.** An owner field (`owner_field`, `hubspot_owner_id`, `OwnerId`) is
   planned only where the record has no owner at preview (else `owner_kept`), and never cleared (`bad_owner`).
11. **One run at a time** per tenant and CRM: a file lock, as `crm-sync` uses.
12. **Audit.** The run's `audit.json` has every call the guard decided (never values); each preview, apply and
    undo is an `integration_events` row with a fixed detail shape; `run_health` gets a `crm-writeback` record.

## Non-goals

Merging companies is [16 CRM cleanup](16-crm-cleanup.md). Creating or deleting records, associations, notes, tasks or sequence enrollments. Writing on a schedule without a
person. Other CRMs (Pipedrive, Attio, Close, Dynamics). Pushing data into Clay. Writing contact details, but for the phone fields a business lists for its monthly
cleanup ([26](26-field-cleanup.md)). Refreshing
a Salesforce token mid-run.

## Design

**Where it lives.** New folder `crm_writeback` in layer 2 beside `crm`; it uses `connections` and `crm` (mapping's
name rules, the Salesforce host check), both added to the module rules. `crm` stays read-only by construction;
criterion 2 in CLAUDE.md names this folder as the one place CRM writes are declared, each also under criterion 3.
`connections()` now skips rows of a kind it wasn't asked for, so a CLI that never imports `crm_writeback` still
works beside a write-back connection; `cli/connect.py` imports it so `make integrations` can connect it.

**Providers**, each operation written out by name so the criterion 3 detector lists it:

| Provider | Reads | POST reads | Writes |
| --- | --- | --- | --- |
| `hubspot-write` | `account` `/account-info/v3/details`; `properties` `/crm/v3/properties/`; `owners` `/crm/v3/owners/` | `read_companies`, `read_contacts`, `read_deals` `/crm/v3/objects/<obj>/batch/read`, 100 a call | `update_companies`, `update_contacts`, `update_deals` `/crm/v3/objects/<obj>/batch/update`, 100 a call |
| `salesforce-write` | `describe` `/services/data/v61.0/sobjects/`; `query` `/services/data/v61.0/query` | | `update` PATCH `/services/data/v61.0/composite/sobjects`, 200 a call, `allOrNone: false` |

HubSpot: a service key or private-app token with `crm.objects.<obj>.read` and `.write` for each object written,
`crm.schemas.<obj>.read`, and `crm.objects.owners.read` when an owner is written. Salesforce: the
app the import signs in with (client id and secret, traded for an access token when a run starts) or a ready access
token, for a user with edit access to the fields, against the org's My Domain host (setting `instance_url`, checked as
the sync checks it). Secrets are `env:GTM_<TENANT>_...` references.

**Settings.** `fields`, `max_records`, `phones` and `max_fixes` (the monthly cleanup only), `score_field`, `owner_field`, Salesforce `instance_url`. Field names pass
the sync mapping's naming rules. There is no mode setting: preview is the command, live is `--apply`.

**changes.json.** `{"crm": "hubspot", "changes": [{"object": "accounts", "record_id": "hubspot:123", "field":
"gtm_score", "value": 42}]}`. Ids are warehouse ids; another CRM's id is refused. A Salesforce id must be 18
letters and digits (the form the sync stores) before it joins a SOQL `IN (...)`.

**Values.** Text up to 1,000 characters, a number, true/false, or null (clear the field). Text may not start with
`=`, `+`, `-` or `@` unless it is a number (a formula when exported to a spreadsheet), and may hold no control
characters. A number field takes a number, a boolean field true/false, an option field one of its options.
Values are compared in one canonical text form: null and `""` are empty, booleans `true`/`false`, a whole number
without `.0`, so `42`, `42.0` and `"42"` match on a number field and a re-run plans nothing.

**Tables** (migration `010_crm_writes.sql`, in the warehouse the connections live in, `out/warehouse.db`):
`integrations` is rebuilt so its kind check allows `crm_write`. `crm_write_runs (tenant, run_id, crm, account,
kind write|undo, undo_of, made_at, settings_sha256, status previewed|applying|applied|stopped, dropped,
approved_by, approved_at, counts)`. `crm_writes (tenant, run_id, crm, object, record_id, field, before, after,
status planned|sending|written|failed|skipped_changed|undone, detail, at)`, keyed by run, object, record and
field; `detail` is the CRM's error code only, never its message. Both are kept at disconnect, like the send log,
so a write can still be undone after reconnecting. Values are the business's own CRM data on its own machine;
they are printed only in the preview and never logged or audited.

**Retries.** A batch update sets fixed values, so the client's retries on 429 and 5xx resend the same values. A
person's edit landing in the seconds between two attempts would be overwritten (known limit).

**Files a run writes.** `out/writeback/<tenant>/<crm>/runs/<run>/preview.json` (the planned rows with before
and after) and `audit.json`; `writeback.lock` beside `runs/`.

## Known limits

- Undo restores values, not history: the CRM shows two edits, and workflows, assignment rules, triggers or
  notifications that a write set off (an owner change above all) are not undone. The preview says so.
- A field changed in the CRM after a batch's re-read and before it lands (seconds, longer under retries) is
  overwritten.
- HubSpot's reads and writes share the portal's daily limit with the sync and Clay.
- A Salesforce access token is got once, when a run starts; an expiry mid-run stops it, and the rest can be applied
  again from a new preview.
- Validation rules and required fields can refuse a record; it is `failed` with the CRM's code.
- Rows keep before and after values until the business deletes them; erase-one-person does not reach them
  (contact-detail fields are never written). A retention rule can come with the hosted app.
- The typed yes proves a terminal, not a person: a program driving a pseudo-terminal could type it. The rule that
  a person says yes is kept by process: the first live writes run only with the owner at the keyboard.
- "yes <count>" shows the person read the count; the first 20 rows are shown, the rest are in `preview.json`.
- The HubSpot and Salesforce reply shapes (batch read and update, 207 errors, property and describe metadata) are
  from their documentation and checked only against fakes until the first live run.
- The CRM's own permissions are the second line of defence: connect with a dedicated integration user (or key)
  that can edit only the allow-listed fields.

## Tests

`tests/crm_writeback/` against fake HubSpot and Salesforce transports: off by default and the kill switch,
connect refusals, schema checks, allow-list and value checks, conflicts, preview sends nothing, re-run plans
nothing, `max_records`, every apply refusal (age, applied, dropped, settings, account, tenant), skipped_changed,
207 and `success: false`, whole-batch 400, timeout leaves `sending`, undo and undo of an undo, approval no and
error and not a terminal, `GuardRefused` with its rule id for each write without a yes. 100% branch coverage;
`writes.toml` gains 4 writes and 3 POST reads, which needs the owner's yes in the pull request.
