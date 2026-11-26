# Gmail setup

Teky uses one Gmail account for four things: reading job alerts from a label, sending outreach you
approved and notifications to you, reading the threads of sent outreach to notice replies and
bounces, and searching for "thanks for applying" and rejection emails, to confirm its own
submits, record applications you sent yourself and mark the ones a company turned down. It asks for two scopes:

- `https://www.googleapis.com/auth/gmail.readonly`
- `https://www.googleapis.com/auth/gmail.send`

It never modifies, labels or deletes mail. The OAuth token is stored in Postgres, encrypted with
`TEKY_SECRET_KEY`. With `TEKY_GMAIL_READONLY=true`, which a practice harness uses, Teky asks for
`gmail.readonly` only and sends nothing.

Run on your own machine, you connect with a Desktop OAuth client and a command (steps 4 and 5). On a
hosted install you connect from the dashboard with a Web application client; step 4 covers both.

## 1. Create a Google Cloud project

1. Open <https://console.cloud.google.com/> and sign in with the Gmail account Teky will use.
2. Create a project from the project picker (any name, for example `teky`) and select it.

## 2. Enable the Gmail API

**APIs & Services → Library**, search for **Gmail API**, and click **Enable**.

## 3. Configure the OAuth consent screen

Google now calls this the **Google Auth Platform**; older consoles show it as **APIs & Services →
OAuth consent screen**.

1. **Branding:** app name `Teky`, your address as the support and developer contact.
2. **Audience:** user type **External** (or **Internal** if this is a Google Workspace account whose
   admin allows it). Leave the publishing status at **Testing** and add your own address under
   **Test users**.
3. **Data access:** add the two scopes above, `gmail.readonly` and `gmail.send`. Google lists them
   as restricted and sensitive scopes; that's expected for an app only you use.

Stay in **Testing**. Publishing the app to **In production** asks for full branding first (a
home page, a privacy policy and an authorized domain you own), which is a lot of setup for an app
only you use.

The catch is that, while the app is in Testing, Google expires refresh tokens for Gmail scopes seven
days after you consent, so Teky loses access once a week. It keeps track of that for you:

- The day before the token runs out, the worker emails you "Teky: Gmail access expires tomorrow"
  with a **Reconnect Gmail** link to `<TEKY_PUBLIC_URL>/api/gmail/connect`. The link needs the Web
  application client from step 4; with a Desktop client, use the command below.
- The dashboard shows a banner across every page from a day before until you reconnect, and Settings
  shows when the current connection expires.
- If Google refuses the token anyway (it lapsed, or you revoked access), the worker records that
  instead of retrying, and the banner says "Gmail access lapsed".

Either way, reconnect from the dashboard (the Reconnect Gmail link in the banner or in Settings, or
the one in the email) when you use a Web application client, or with this command when you use a
Desktop client:

```sh
cd ~/teky/backend && uv run teky auth gmail
```

If you did publish the app to production, its tokens don't expire; set
`TEKY_GMAIL_TOKEN_TTL_DAYS=0` in `.env` to turn the reminder and the expiry banner off. A token
Google refuses is still reported.

## 4. Create an OAuth client

Which kind depends on where Teky runs. The two are not interchangeable: `teky auth gmail` needs a
Desktop client, and the dashboard's connect page needs a Web application one.

**On your own machine: a Desktop client.**

1. **Clients** (or **Credentials → Create credentials → OAuth client ID**).
2. Application type **Desktop app**, any name.
3. Download the JSON and save it as `secrets/google_client.json` in the repo root:

   ```sh
   mkdir -p secrets
   mv ~/Downloads/client_secret_*.json secrets/google_client.json
   ```

`secrets/` is gitignored. To keep the file elsewhere, point `TEKY_GOOGLE_CLIENT_SECRETS` at it.

**Hosted: a Web application client.**

1. Same place, application type **Web application**.
2. Under **Authorized redirect URIs**, add `<TEKY_PUBLIC_URL>/api/gmail/callback`, for example
   `https://teky.example.com/api/gmail/callback`. Teky sends Google back to the address in
   `TEKY_PUBLIC_URL`, so they have to match.
3. Download the JSON and copy it into the server's data volume as `secrets/google_client.json`
   ([deploy/README.md](../deploy/README.md) section 5 has the commands).

## 5. Connect the account

On a hosted install, open Settings in the dashboard and click **Connect Gmail**; Google's consent
screen opens and sends you back to Teky (the Web application client from step 4 and
`TEKY_SECRET_KEY` have to be in place first). On your own machine, do this:

Set `TEKY_SECRET_KEY` in `.env` first, at least 16 characters (the command checks it before opening
the browser):

```sh
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

Then, with Postgres running and migrations applied:

```sh
cd backend
uv run alembic upgrade head
uv run teky auth gmail
```

A browser opens on Google's consent screen. Leave both permissions ticked: without send access,
outreach and email notifications can't go out, and Settings in the dashboard says so. On success the
command prints `Gmail connected.`

Connect again when the token expires, as described in step 3; reconnecting starts a new seven days.
To change `TEKY_SECRET_KEY` without reconnecting, move the old value to
`TEKY_PREVIOUS_SECRET_KEY`, set the new one, and run `uv run teky secrets rotate`.

## 6. Set up job alerts

Teky only sees jobs the platforms email you, so make the alerts broad and let `preferences.yaml` do
the filtering. Daily alerts work well with the default 14-day lookback (`TEKY_GMAIL_LOOKBACK_DAYS`).

| Platform    | How to create an alert                                                                  | Sender Teky recognizes                 |
| ----------- | --------------------------------------------------------------------------------------- | -------------------------------------- |
| LinkedIn    | Run a job search, turn on **Set alert**, and pick email delivery in the alert settings. | `jobalerts-noreply@linkedin.com`       |
| Handshake   | Save a job search and turn on email notifications for it.                               | `notifications@mail.joinhandshake.com` |
| Indeed      | Run a search and choose to get new jobs for it by email.                                | `alert@indeed.com`                     |
| Hiring Cafe | Save a search and enable email alerts.                                                  | `alerts@hiring.cafe`                   |

Parsers match on the sender's domain (`linkedin.com`, `joinhandshake.com`, `indeed.com`,
`hiring.cafe`, `hiringcafe.com`, subdomains included) and on the subject, so other mail from the
same platform, such as application updates or messages, is recorded and skipped.

## 7. Label the alerts `teky-alerts`

Teky reads job alerts only from `label:teky-alerts newer_than:14d`. The label name comes from
`TEKY_GMAIL_ALERT_LABEL` (default `teky-alerts`). Outside the label it only searches mail from the
last 180 days about applications, by phrases like "thanks for applying" or "other candidates": the
import of applications you sent yourself, and companies' rejections and interviews, looks back 180
days, while confirming a submit Teky couldn't watch finish looks back only 7 days. With `TEKY_GMAIL_ATS_SENDERS_ONLY=true` that search is limited to mail from job-application
senders (Greenhouse, Workday and the like) and from companies you have a submitted application
with; LinkedIn Easy Apply notices are then not read.

1. In Gmail, paste this into the search bar:

   ```text
   from:(jobalerts-noreply@linkedin.com OR joinhandshake.com OR alert@indeed.com OR hiring.cafe OR hiringcafe.com)
   ```

2. Open the search options (the sliders icon) and click **Create filter**.
3. Tick **Apply the label**, choose **New label…**, and name it `teky-alerts`. Optionally tick
   **Skip the Inbox**.
4. Tick **Also apply filter to matching conversations** so the alerts you already have are picked
   up, then **Create filter**.

## 8. Check it

With the API and worker running, Settings in the dashboard shows the alert label and lookback it
uses, and flags it when outreach email can't be sent. On your own machine you can start a run
without waiting for the schedule (these addresses only work locally; a hosted API refuses requests
that don't come through Cloudflare Access):

```sh
curl -X POST http://localhost:8000/api/ingest/run
curl http://localhost:8000/api/ingest/runs     # status, counts and errors of recent runs
```

The worker also logs an `ingest.run` line with the same counts.
