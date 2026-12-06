# Bring your own calendar

When a new inbound lead comes in (a demo request, a pricing question), GTM Stack's inbound routing picks the rep
and finds that rep's first free 30-minute slot. With your calendar connected, it reads your reps' real Google
Calendar or Outlook (Microsoft 365) free/busy and, once a person approves, puts a private hold on the rep's
calendar.

**What each person sees**

- **The rep:** a 30-minute busy block called "Hold: inbound lead", naming the inbound submission. The rep then
  contacts the lead and turns the hold into a meeting.
- **The lead:** nothing from the calendar. They aren't invited and get no email from it, and GTM Stack keeps only
  a hash of their email address.

**Approvals.** Like every write in GTM Stack, a hold waits for a person's yes. Until then the lead is assigned with
its proposed slot. When the hold is approved later, GTM Stack checks the slot again: if it has passed or been
taken, it uses the rep's next free slot, or leaves the booking to the rep.

## Before you start

- A Google Workspace or Microsoft 365 admin, to create the app and grant access (about 20 minutes).
- One account that does the booking, such as `scheduling@yourcompany.example`. Use a shared account, not one
  person's, so booking keeps working when someone leaves. Every rep's calendar is shared with this account,
  **with permission to make changes to events** (free/busy only is not enough to add a hold).
- The machine or scheduler that runs GTM Stack, where you can add secret values (see
  [integrations.md](integrations.md#connect-a-provider)).
- Your reps' ids in GTM Stack: the owner ids from your CRM, plus `sdr-01` to `sdr-04` for the SDR queue.
  `make integrations ARGS="--tenant acme list"` and your CRM import show them.

## Step 1: create the app and get a refresh token

### Google Calendar

1. Go to https://console.cloud.google.com, create a project, and open **APIs & Services > Library**. Enable
   **Google Calendar API**.
2. Under **APIs & Services > OAuth consent screen**, choose **Internal** (for Workspace) and save. An app left as
   External in "Testing" status has its sign-in expire after 7 days.
3. Under **APIs & Services > Credentials**, click **Create credentials > OAuth client ID**, choose **Web
   application**, and add `https://developers.google.com/oauthplayground` as an authorized redirect URI. Keep the
   client ID and client secret.
4. Open https://developers.google.com/oauthplayground. Click the gear icon, tick **Use your own OAuth
   credentials**, and paste the client ID and secret.
5. In **Input your own scopes**, enter
   `https://www.googleapis.com/auth/calendar.freebusy https://www.googleapis.com/auth/calendar.events https://www.googleapis.com/auth/calendar.calendarlist.readonly`,
   click **Authorize APIs**, and sign in as the booking account.
6. Click **Exchange authorization code for tokens** and keep the **refresh token**.
7. Each rep shares their calendar with the booking account (**Settings and sharing > Share with specific people >
   Make changes to events**), and the booking account accepts it so it appears in its calendar list. A Workspace
   admin can grant this for everyone at once.

### Outlook (Microsoft 365)

1. Go to https://entra.microsoft.com > **App registrations > New registration**. Add the redirect URI your
   sign-in tool uses (for example `https://oauth.pstmn.io/v1/callback` for Postman).
2. Under **API permissions**, add the delegated Microsoft Graph permissions `Calendars.ReadWrite`,
   `Calendars.ReadWrite.Shared` and `offline_access`, then click **Grant admin consent**.
3. Under **Certificates & secrets**, create a client secret. Keep its value, the **Application (client) ID** and
   the **Directory (tenant) ID** from the Overview page.
4. Sign in once as the booking account with those scopes (Postman's OAuth 2.0 helper works) and keep the
   **refresh token**.
5. Each rep shares their calendar with the booking account with **Can edit** (Outlook: **Share > Can edit**).

Microsoft refresh tokens last 90 days. Repeat step 4 at least every 90 days, and before then if `test` fails
with "sign in again". The hosted app will handle this sign-in for you.

## Step 2: connect, test, turn on

Add the three values where GTM Stack runs, named for your business (here `acme`): `GTM_ACME_CAL_CLIENT_ID`,
`GTM_ACME_CAL_CLIENT_SECRET` and `GTM_ACME_CAL_REFRESH_TOKEN`. Then:

```
make integrations ARGS="--tenant acme connect google_calendar \
  --secret client_id=env:GTM_ACME_CAL_CLIENT_ID --secret client_secret=env:GTM_ACME_CAL_CLIENT_SECRET \
  --secret refresh_token=env:GTM_ACME_CAL_REFRESH_TOKEN \
  --setting reps=sdr-01=ana@acme.example,sdr-02=ben@acme.example --setting timezone=America/New_York --setting hours=9-17"
make integrations ARGS="--tenant acme test google_calendar"
make integrations ARGS="--tenant acme enable google_calendar"
```

For Outlook, use `outlook` and add `--setting directory_id=<Directory (tenant) ID>`.

| Setting | What it is | Default |
| --- | --- | --- |
| `reps` | each rep id and their calendar address: `rep=calendar,rep=calendar` | required |
| `timezone` | your business's time zone, such as `America/New_York` | `UTC` |
| `hours` | working hours, whole hours: `9-17` | `9-17` |
| `directory_id` | Outlook only: the Microsoft Directory (tenant) ID; not a secret | required for Outlook |

The test signs in and, for every rep, reads the next hour of free/busy and checks the booking account can add
events. It is free and writes nothing. Common failures:

- `sign-in failed, HTTP 400 (sign in again ...)`: the refresh token expired or was revoked. Redo step 1's
  sign-in.
- `... is not shared with edit rights`: that rep shares free/busy only. Ask them to share with "Make changes"
  ("Can edit" in Outlook).
- `no free/busy for a rep's calendar`: the calendar address is wrong, or it isn't shared with the booking account.

A business books on one calendar system at a time: turn one off before turning the other on.

Then prove a real booking works, once:

```
make integrations ARGS="--tenant acme calendar-test"
```

It names the first rep in `reps`, their calendar and the first free 30-minute slot from tomorrow on, in your time
zone. Then it asks you to type `yes` to put a hold titled "GTM Stack test hold (removed at once)" there, and `yes`
again to remove it. If you say no to the removal, or it fails, it tells you to remove the hold by hand. Either way
`make integrations ARGS="--tenant acme events"` lists the result.

`GTM_SENDING_MODE` doesn't stop calendar holds. To stop them, `disable` the calendar.

## How slots are chosen

- 30 minutes long, on weekdays, inside `hours` in `timezone`, at least 15 minutes from now, and clear of every
  busy block. One `hours` setting covers all reps for now, so lunch breaks and personal hours come from each
  rep's own busy blocks.
- A rep with no mapped calendar, or a calendar that can't be read, counts as a calendar outage: the lead moves to
  the next SDR, or the rep books by hand, as without a connected calendar.
- Each lead gets one hold id, so sending a hold again (after a lost reply, or for a new slot) never adds a second
  event.
- Sign-in happens when a run starts. The access token is kept only in memory and renewed if it expires
  mid-run.

## Turn off or offboard

- `disable google_calendar` stops new holds right away and keeps the settings.
- `disconnect google_calendar` also deletes the secret references and logs the step. Then remove the app's access:
  in Google, the booking account's Third-party access page; in Microsoft, delete the client secret.
- Holds already on rep calendars stay there. Reps delete them like any event.
