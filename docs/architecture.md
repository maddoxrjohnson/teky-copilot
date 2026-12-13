# Architecture

Teky is one Python package (`backend/src/teky`) run as two processes, an API and an arq worker, plus
a Next.js dashboard and a Chrome extension that both talk only to the API. Postgres holds all state.
Redis is only the job queue, so anything in it can be lost and rebuilt from the database. The same
containers run on a server behind Cloudflare Access; see [deploy/README.md](../deploy/README.md).

## Modules

| Package          | What it holds                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `domain/`        | Enums, the application and outreach state machines, job and contact normalization. No I/O.                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `db/`            | SQLAlchemy 2 models. Relationships are `lazy="raise"`, since lazy loads can't run under asyncio, so every load is explicit.                                                                                                                                                                                                                                                                                                                                                                                                          |
| `services/`      | The pipeline, one module per step: `ingestion`, `scoring`, `tailoring`, `applying`, `copilot`, `contacts`, `suggestions`, `outreach`, `notifications`, plus `workflow` (the only place statuses change) and `demo`. Also `board_polling`, `watchlist` and `company_lists` (company boards), `feed_ingest` (public job lists), `confirmations` and `outside_applications` (mail about applications), `ratings`, `ats_accounts` and `sign_ins` (stored logins), `practice` and `harness_sync` (the practice harness) and `carry_over`. |
| `ingest/`        | Gmail client and OAuth, the encrypted token store, per-platform alert parsers and the LLM fallback extractor, the public job-list feeds in `feeds/` and the Adzuna client.                                                                                                                                                                                                                                                                                                                                                           |
| `ats/`           | Board clients for Greenhouse, Lever, Ashby, Workday, SmartRecruiters, iCIMS, SuccessFactors, Taleo and Oracle; discovery of a company's board from its careers page or slug guesses; the Brave search for boards; the resolver that matches a listing to a posting.                                                                                                                                                                                                                                                                  |
| `resume/`        | The master resume model, requirement extraction, tailoring, the truthfulness guard, LaTeX rendering, Tectonic compiling, the one-page fit loop and PDF text read-back.                                                                                                                                                                                                                                                                                                                                                               |
| `apply/`         | The Playwright browser guard, form field extraction, answer mapping, escalation rules, and per-ATS adapters: Greenhouse, Lever, Ashby, Eightfold, iCIMS and Oracle (the last two stop for a person), IBM (reached with a saved Google login), Workday (signs in with a stored account and fills its wizard page by page), one that reads a Greenhouse form embedded in a company's page, and the generic adapter for everything else.                                                                                                |
| `network/`       | Contact discovery from team pages, GitHub and Brave Search; role classification; email pattern inference with an MX check and optional Hunter verification; outreach drafting and its checks; send-slot scheduling.                                                                                                                                                                                                                                                                                                                  |
| `llm/`           | A small `LLM` protocol with one method, `structured()`, which returns a validated Pydantic model. `AnthropicLLM` implements it with prompt caching on system prompts, `FakeLLM` serves tests and `DemoLLM` demo mode. `untrusted.py` fences outside text in prompts.                                                                                                                                                                                                                                                                 |
| `api/`           | FastAPI routes under `/api`, Pydantic response schemas, cursor pagination and error mapping, and the middleware: host check, Cloudflare Access guard, origin check and security headers.                                                                                                                                                                                                                                                                                                                                             |
| `worker/`        | arq task functions and the cron schedule, plus enqueue helpers with deterministic job ids.                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `http.py`        | The shared `httpx` client: per-host token-bucket rate limit, retries with backoff and `Retry-After`, and the platform denylist.                                                                                                                                                                                                                                                                                                                                                                                                      |
| `observability/` | Prometheus counters and histograms, the request metrics middleware, and OpenTelemetry tracing setup.                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `redaction.py`   | The structlog processor that blanks secret-looking keys and values in every log line.                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `config.py`      | Every setting, read from `TEKY_*` environment variables or `.env`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |

## Data model

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'-apple-system, Segoe UI, Helvetica, Arial, sans-serif','fontSize':'14px','primaryColor':'#ffffff','primaryBorderColor':'#cbd5e1','primaryTextColor':'#1f2937','secondaryColor':'#f1f5fd','tertiaryColor':'#f6f7f9','lineColor':'#94a3b8','textColor':'#374151','clusterBkg':'#f8fafc','clusterBorder':'#e2e8f0','edgeLabelBackground':'#ffffff','actorBkg':'#f1f5fd','actorBorder':'#3b6fd8','actorTextColor':'#1f2937','actorLineColor':'#cbd5e1','signalColor':'#64748b','signalTextColor':'#374151','labelBoxBkgColor':'#f6f7f9','labelBoxBorderColor':'#cbd5e1','noteBkgColor':'#fdf8ee','noteBorderColor':'#e9d3a6','noteTextColor':'#374151','activationBkgColor':'#effaf8','activationBorderColor':'#0f8a7e','sequenceNumberColor':'#ffffff','attributeBackgroundColorOdd':'#ffffff','attributeBackgroundColorEven':'#f8fafc'},'flowchart':{'curve':'basis','padding':12},'sequence':{'mirrorActors':false}}}%%
erDiagram
    companies ||--o{ jobs : posts
    companies ||--o{ contacts : employs
    jobs ||--|{ job_sources : "seen on"
    jobs ||--o| applications : "applied to by"
    jobs ||--o{ resume_versions : "tailored for"
    jobs ||--o| job_ratings : "rated as"
    applications }o--o| resume_versions : uses
    applications ||--o| prepared_forms : "filled as"
    prepared_forms }o--o| resume_versions : attaches
    applications ||--o{ outreach_drafts : "followed up by"
    contacts ||--o{ outreach_drafts : receives
    outreach_drafts ||--o| outreach_drafts : "follow-up of"

    companies {
        uuid id
        string normalized_name UK
        string domain
        enum ats_provider
        string ats_slug
        timestamp ats_checked_at
        bool watched "board polled on a schedule"
    }
    jobs {
        uuid id
        string title
        string location
        enum workplace
        text apply_url
        enum ats_provider
        string ats_job_id
        float fit_score
        string dedupe_key UK
        string role_key
    }
    job_ratings {
        uuid id
        enum verdict "yes, maybe or no"
        text reason
        enum source "manual, applied or dismissed"
        timestamp rated_at
    }
    job_sources {
        uuid id
        enum source
        string external_id
        text url
        jsonb raw
    }
    applications {
        uuid id
        enum status
        enum channel "ats, copilot or outside"
        timestamp applied_at "set just before the click"
        timestamp submitted_at
        enum outcome "none, rejected, interview, offer"
        text failure_reason
    }
    resume_versions {
        uuid id
        text tex_source
        text pdf_path
        array source_fact_ids
        bool verified
        jsonb tailored "bullet outcomes"
    }
    prepared_forms {
        uuid id
        string adapter
        jsonb fields
        jsonb answers
        jsonb blockers
        text screenshot_path
        text confirmation_text
    }
    contacts {
        uuid id
        string full_name
        enum kind
        string email
        enum email_status
        text linkedin_url "stored, never fetched"
        float confidence
    }
    outreach_drafts {
        uuid id
        enum status
        enum kind
        text body
        string to_email "frozen at review"
        array fact_ids
        timestamp scheduled_for
        timestamp send_claimed_at "set just before Gmail"
        string gmail_thread_id
    }
```

Tables that stand on their own:

- `review_items`: the queue. `kind` is `application`, `outreach` or `needs_human`, `subject_id`
  points at the application or draft, and a partial unique index allows only one pending item per
  subject.
- `events`: an append-only log of every status change, fit score, prepared form, ingest run and
  review decision, with a JSON payload. The dashboard's timelines read from it.
- `notifications`: the outbox (see below).
- `oauth_credentials`: the Gmail token, Fernet-encrypted with a key derived from `TEKY_SECRET_KEY`,
  and the scopes actually granted.
- `ingested_emails`: every Gmail message id seen, including unrecognized ones, so nothing is fetched
  twice.
- `copilot_pairings`: SHA-256 hashes of extension pairing tokens.
- `feed_cursors`: where each public job list was last read up to (an ETag or the newest posting
  time), with a failure count and the last error.
- `ats_accounts`: the accounts Teky made on companies' ATSs (Workday wants one per tenant), keyed by
  the tenant's host. The password is Fernet-encrypted like the Gmail token, and timestamps record
  verification, the last use and the once-a-day resend and reset attempts.

## Job pipeline

Jobs come in four ways, and all of them end in the same upsert and ATS lookup below:

- `ingest` reads the Gmail alerts. It runs on a cron (every `TEKY_INGEST_INTERVAL_MINUTES`, plus up
  to `TEKY_INGEST_JITTER_SECONDS` of random delay) or on demand through `POST /api/ingest/run`. A
  Postgres advisory lock keeps two runs from overlapping.
- `poll_boards` reads the boards of watched companies directly from their ATS APIs (companies named
  in `preferences.yaml`, in a ready-made company list, added in Settings, or found by `search_boards`).
  It runs hourly, but each board is only due every `TEKY_BOARD_POLL_INTERVAL_HOURS` (6). New titles
  go through a fast-model title check against the preferences before anything is saved, and a job gone
  from its board on two polls in a row is marked closed. `search_boards` runs weekly and uses Brave
  Search to find more boards, adding a limited number of them to the watchlist.
- `poll_feeds` reads the public job lists named under `discovery.feeds` (GitHub new-grad and
  internship lists, Jobicy), each from a cursor kept in `feed_cursors`, with the same title check.
  Teky reads the list itself and never a job's own link.
- `poll_adzuna` searches Adzuna by the preferences' titles and places every two hours, within a
  fixed number of queries per run.

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'-apple-system, Segoe UI, Helvetica, Arial, sans-serif','fontSize':'14px','primaryColor':'#ffffff','primaryBorderColor':'#cbd5e1','primaryTextColor':'#1f2937','secondaryColor':'#f1f5fd','tertiaryColor':'#f6f7f9','lineColor':'#94a3b8','textColor':'#374151','clusterBkg':'#f8fafc','clusterBorder':'#e2e8f0','edgeLabelBackground':'#ffffff','actorBkg':'#f1f5fd','actorBorder':'#3b6fd8','actorTextColor':'#1f2937','actorLineColor':'#cbd5e1','signalColor':'#64748b','signalTextColor':'#374151','labelBoxBkgColor':'#f6f7f9','labelBoxBorderColor':'#cbd5e1','noteBkgColor':'#fdf8ee','noteBorderColor':'#e9d3a6','noteTextColor':'#374151','activationBkgColor':'#effaf8','activationBorderColor':'#0f8a7e','sequenceNumberColor':'#ffffff','attributeBackgroundColorOdd':'#ffffff','attributeBackgroundColorEven':'#f8fafc'},'flowchart':{'curve':'basis','padding':12},'sequence':{'mirrorActors':false}}}%%
flowchart TD
    A(Gmail: label:teky-alerts newer_than:14d) --> B{Parser for the sender?}
    A2(Watched boards, job lists, Adzuna) --> E
    B -- linkedin.com, joinhandshake.com,<br/>indeed.com, hiring.cafe --> C(Platform parser)
    B -- recognized but unparsed --> D(LLM fallback extractor)
    C --> E(JobPosting)
    D --> E
    E --> F(Upsert job by dedupe key<br/>company + title + location)
    F --> G(Find company ATS board<br/>careers page, slug guesses)
    G --> H{Resolver match<br/>above 0.82?}
    H -- yes --> I(Link to ATS posting,<br/>merge duplicates)
    H -- no --> J(Platform-only job)
    I --> K(Prefilter: excluded keywords,<br/>locations)
    J --> K
    K -- rejected --> X(fit_score 0, kept for the record)
    K -- passes --> L(LLM fit score)
    L -- no description --> W(Provisional score,<br/>needs description)
    W -- pasted, or sent by the extension --> L
    L -- below min_fit_score --> Y(Kept, not applied)
    L -- passes, under the daily cap --> M(Application<br/>channel ats or copilot<br/>status matched)
    M --> N(enqueue tailor)

    classDef source fill:#eef3fc,stroke:#3b6fd8,color:#1f2937
    classDef link fill:#ebf8f6,stroke:#0f8a7e,color:#1f2937
    classDef score fill:#fdf6e7,stroke:#b7791f,color:#1f2937
    classDef apply fill:#fdf0f2,stroke:#d6455d,color:#1f2937
    classDef muted fill:#f6f7f9,stroke:#94a3b8,color:#4b5563
    class A,A2,B,C,D,E source
    class F,G,H,I,J link
    class K,L,W score
    class M,N apply
    class X,Y muted
```

Alert emails carry no description, and Teky never opens the boards they link to, so a job the ATS
lookup couldn't resolve is scored from its title, company and location and marked
`fit_provisional`. Only a job with a description (from the ATS, or captured by the user) and a
score that read it can become an application or use up the daily cap. A description comes in
through `PUT /api/jobs/{id}/description` (pasted on the Jobs page) or
`PUT /api/copilot/jobs/{id}/description` (the extension's "Send this job to Teky", which reads the
description container of the listing the user has open, only on that click). Either one records a
`description_added` event and queues `rescore_job`, which rescores the job (a `fit_rescored` event
holds the old and new scores) and runs the apply step; the next ingest pass does the same if that
job was lost. The text is stored as untrusted and only reaches a model fenced in an
`<untrusted>` block. Should tailoring still meet a job with no description, it withdraws the
application before anything went out and the job waits for a description again.

The extension's send now goes to `POST /api/copilot/jobs` with what it read off the page: title,
company, place, description and, on LinkedIn, whether the Apply button is Easy Apply or the
company's site (with the company's address when the page carries it in a link; nothing is clicked
or followed). A board's listing is upserted like an alert's posting, keyed by its listing id and
then by company, title and place, so a job Teky didn't have yet is made from the page. Each send
records a `sent_from_extension` event, and once the job is scored with a description the apply
step gives it an application whatever its score, daily cap or reapply wait, as the dashboard's
"Create application" does; the reason on the move to `matched` notes a score
under the bar. Easy Apply goes on the copilot channel; otherwise the channel follows the ATS
lookup. A send from a page off the boards is taken for the company's apply page: it's tied to the
job the same tab's opener sent last (or, with the user's confirmation, to one with a close title
and company), becomes the job's `apply_url`, names the company's board when its address shows
one, and records `apply_page_linked`, which brings the job back through the ATS lookup on the next
pass even though it was scored. If that finds the listing, an application still at `matched` or
earlier moves to the ATS channel; one tailored for the copilot stays there.

A job has at most one application on its way (`applications.job_id` is unique among those not yet
submitted, rejected, withdrawn or failed), and applying before never stops the user from applying
again by hand. A posting of the same company, title and location that turns up after the old one
closed, or under a new ATS id, becomes a job of its own that shares the old one's `role_key`. Teky
only applies to a role by itself again `TEKY_REAPPLY_AFTER_DAYS` (90) after the last submit, or
`TEKY_REAPPLY_AFTER_REJECTION_DAYS` (30) after one the company turned down. A submit Teky couldn't
watch finish (a CAPTCHA after the click, a window the user finished, the extension filling it in
their Chrome) waits as `needs_human` until `confirm_applications`, every ten minutes, finds the ATS's
"thanks for applying" email from the last 7 days and moves it to `submitted`; with nothing waiting,
Gmail isn't touched. Applications the user sent without Teky come in hourly from their confirmation
emails, looking back 180 days: a regex prefilter, then one fast
model call per email for the company and title, recorded as `submitted` on channel `outside`. The
same pass reads the companies' answers and marks the application they name, Teky's or the
user's: `rejected`, or `interview` for an interview, phone screen or post-review assessment. One
that names no role only counts when the company has a single waiting application. Mail is read
oldest first, so the confirmation is on record before its answer, and an offer is never
overwritten.

Tailoring runs as its own job. It extracts the posting's requirements with the fast model, drafts
with the smart model, runs both guard layers (retrying up to twice with the violations fed back),
reverts whatever still fails, renders LaTeX, and compiles with Tectonic, dropping the lowest-ranked
bullet and recompiling until the PDF is one page. The PDF's text is then read back, and a bullet
that can't be found sends the application to `needs_human`. On success an ATS application moves to
`tailored` and a prepare job is queued. A copilot application goes straight to `pending_review`,
since there's no form to prepare.

## Two-stage apply

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'-apple-system, Segoe UI, Helvetica, Arial, sans-serif','fontSize':'14px','primaryColor':'#ffffff','primaryBorderColor':'#cbd5e1','primaryTextColor':'#1f2937','secondaryColor':'#f1f5fd','tertiaryColor':'#f6f7f9','lineColor':'#94a3b8','textColor':'#374151','clusterBkg':'#f8fafc','clusterBorder':'#e2e8f0','edgeLabelBackground':'#ffffff','actorBkg':'#f1f5fd','actorBorder':'#3b6fd8','actorTextColor':'#1f2937','actorLineColor':'#cbd5e1','signalColor':'#64748b','signalTextColor':'#374151','labelBoxBkgColor':'#f6f7f9','labelBoxBorderColor':'#cbd5e1','noteBkgColor':'#fdf8ee','noteBorderColor':'#e9d3a6','noteTextColor':'#374151','activationBkgColor':'#effaf8','activationBorderColor':'#0f8a7e','sequenceNumberColor':'#ffffff','attributeBackgroundColorOdd':'#ffffff','attributeBackgroundColorEven':'#f8fafc'},'flowchart':{'curve':'basis','padding':12},'sequence':{'mirrorActors':false}}}%%
sequenceDiagram
    autonumber
    participant W as Worker
    participant DB as Postgres
    participant B as Chromium (denylisted)
    participant F as ATS form
    actor U as You
    participant API as API

    W->>DB: load application (tailored)
    W->>B: new context, route + DNS blocks
    B->>F: open form
    W->>B: extract fields, fill from profile, resume, answer bank, LLM
    W->>B: screenshot, close (no submit)
    alt blockers (CAPTCHA, login wall, required field unanswered, low confidence)
        W->>DB: prepared form, status needs_human, notification
    else clean
        W->>DB: prepared form, status pending_review, review item
    end
    U->>API: review resume diff and answers, edit, approve
    API->>DB: status approved
    API->>W: enqueue submit (one try)
    W->>DB: advisory lock, check daily cap, status submitting
    W->>B: open form again
    W->>B: refill exactly the approved answers
    W->>W: compare fields with the approved form
    alt mismatch, new blocker, or dry run
        W->>DB: screenshot, status needs_human
    else
        W->>DB: commit applied_at
        W->>F: click submit
        W->>DB: confirmation text, screenshot, status submitted
    end
```

Details that matter:

- The slow parts (browser, LLM) run with no transaction open. On the way back the worker locks the
  application and drops its result if the application moved on in the meantime.
- A failed or timed-out prepare deletes any older prepared form, so a stale form can never be what a
  later approval submits.
- `applied_at` is committed before the click and cleared only if nothing was clicked. Combined with
  `max_tries=1`, a worker that dies mid-submit can't click twice. The sweep hands any application
  stuck in `submitting` to a person.
- Every prepare and submit records a Playwright trace and screenshots under
  `var/artifacts/applications/<id>/`.
- Copilot applications skip prepare and submit. The extension asks the API for the approved packet,
  answers for the fields it read from the page, and the resume PDF, then reports "submitted" once
  you've pressed the button yourself.

## Outreach

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'-apple-system, Segoe UI, Helvetica, Arial, sans-serif','fontSize':'14px','primaryColor':'#ffffff','primaryBorderColor':'#cbd5e1','primaryTextColor':'#1f2937','secondaryColor':'#f1f5fd','tertiaryColor':'#f6f7f9','lineColor':'#94a3b8','textColor':'#374151','clusterBkg':'#f8fafc','clusterBorder':'#e2e8f0','edgeLabelBackground':'#ffffff','actorBkg':'#f1f5fd','actorBorder':'#3b6fd8','actorTextColor':'#1f2937','actorLineColor':'#cbd5e1','signalColor':'#64748b','signalTextColor':'#374151','labelBoxBkgColor':'#f6f7f9','labelBoxBorderColor':'#cbd5e1','noteBkgColor':'#fdf8ee','noteBorderColor':'#e9d3a6','noteTextColor':'#374151','activationBkgColor':'#effaf8','activationBorderColor':'#0f8a7e','sequenceNumberColor':'#ffffff','attributeBackgroundColorOdd':'#ffffff','attributeBackgroundColorEven':'#f8fafc'},'flowchart':{'curve':'basis','padding':12},'sequence':{'mirrorActors':false}}}%%
sequenceDiagram
    autonumber
    participant W as Worker
    participant S as Team pages, GitHub, Brave, Hunter
    participant DB as Postgres
    actor U as You
    participant G as Gmail

    W->>DB: sweep finds an approved or submitted application
    W->>S: discover people (rate limited, denylisted)
    W->>W: classify roles, infer emails, MX check
    W->>DB: contacts ranked by confidence
    W->>W: draft for the best two, citing fact ids
    W->>W: check claims against those facts, retry once
    W->>DB: drafts pending_review (problems shown on the review item)
    U->>DB: edit, approve
    DB->>DB: schedule a slot: weekday, working hours, 12 min gap, up to 40 min jitter, daily cap
    W->>DB: due? commit send_claimed_at
    W->>G: send plain text (one try)
    W->>DB: sent, thread id
    loop every 15 minutes
        W->>G: read thread
        W->>DB: replied or bounced, notification
    end
    W->>DB: no reply after N business days: one follow-up draft for review
```

A thread can only ever get one automated follow-up (`follow_up_of_id` is unique), and a reply
cancels any follow-up still waiting. LinkedIn notes never go through Gmail: the extension inserts an
approved note into the dialog you opened, and you send it.

## Notifications outbox

Notifications are rows written in the same transaction as the change that calls for them, so a
`needs_human` notification exists exactly when the application moved there. A cron every minute
claims due rows with `SELECT ... FOR UPDATE SKIP LOCKED`, renders them, and sends them through Gmail
(or to the worker log when Gmail isn't connected). Alerts are coalesced: they wait until the first
of them is `TEKY_NOTIFY_BATCH_MINUTES` old (10 by default), then every pending alert goes out in one
email listing each with its dashboard link, and all of them are marked sent in the transaction that
holds their locks. Failures retry with exponential backoff capped at an hour, and a row is marked
failed after six attempts. The daily
digest is a row with a per-day dedupe key, written hourly but only once a day at `TEKY_DIGEST_HOUR`
in the preferences timezone.

## Observability

Both processes log through structlog (JSON with `TEKY_LOG_JSON=true`), with the redaction processor
last before rendering. The API serves Prometheus metrics at `/metrics` and the worker on
`TEKY_WORKER_METRICS_PORT` (9101): request counts and latency by route, task durations, LLM calls,
tokens and estimated cost per model, application and outreach transitions, outcomes, ingest run and
item counts, and blocked-host hits by layer (`http` or `browser`). With `TEKY_OTEL_ENDPOINT` set,
both export OpenTelemetry traces over OTLP/HTTP, httpx calls included.
`docker compose --profile observability up` runs Jaeger to receive them.

The analytics page (`GET /api/analytics`) is computed from the database rather than from metrics:
the funnel from discovered to heard back, weekly activity, response rates by platform and by resume,
and the median time to hear back, using the outcome you record on each application.

## Demo mode

`TEKY_DEMO=1` swaps the profile, preferences and resume for their `.example` files, replaces the LLM
with `DemoLLM`, replaces the HTTP transport with one that refuses every request, never opens Gmail,
keeps the worker from starting a browser, and forces dry run on after every other setting is read.
`teky demo` additionally creates, migrates and seeds a `<name>_demo` database, and
`compose.demo.yaml` runs the same thing with its own volume and no `.env`.

## Worker schedule

| Task                                                                                                                                                                | When                                 | Notes                                                                                         |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------ | --------------------------------------------------------------------------------------------- |
| `ingest`                                                                                                                                                            | every 30 min by default, with jitter | advisory lock; also on demand                                                                 |
| `sweep_applications`                                                                                                                                                | every 10 min                         | re-queues lost prepare and submit jobs, recovers stuck submits                                |
| `dispatch_notifications`                                                                                                                                            | every minute                         | outbox, one try per run                                                                       |
| `confirm_applications`                                                                                                                                              | every 10 min, at :04                 | confirms submits the page couldn't, from the ATS's email; one try                             |
| `import_outside_applications`                                                                                                                                       | hourly, at :17                       | applications you sent yourself, and companies' replies to any; one try                        |
| `poll_boards`                                                                                                                                                       | hourly, at :41                       | watched companies' boards that are due; one try, resumes with the oldest next hour            |
| `poll_feeds`                                                                                                                                                        | hourly, at :53                       | public job lists, each from its own cursor; one try                                           |
| `poll_adzuna`                                                                                                                                                       | every 2 hours, at :23                | needs the Adzuna key; one try, so a rerun never spends the key's allowance twice              |
| `search_boards`                                                                                                                                                     | Mondays, 06:13                       | needs the Brave key; finds company boards to watch; one try                                   |
| `daily_digest`                                                                                                                                                      | hourly                               | writes the digest once, at the digest hour                                                    |
| `remind_gmail_expiry`                                                                                                                                               | hourly, at :30                       | one email per connection, about a day before Google stops the token                           |
| `send_outreach`                                                                                                                                                     | every 5 min                          | only with `TEKY_OUTREACH_ENABLED`; one try; never retried automatically                       |
| `track_outreach`                                                                                                                                                    | every 15 min                         | only with `TEKY_OUTREACH_ENABLED`; schedules approved email, reads threads, drafts follow-ups |
| `tailor`, `prepare_application`, `submit_application`, `handoff_application`, `discover_contacts`, `suggest_outreach`, `rescore_job`, `import_resume`, `ingest_now` | queued                               | each with a deadline below its arq timeout, so failures are recorded                          |

## Safety controls

| Control                    | Where                                                         | What it stops                                                                                                                                         |
| -------------------------- | ------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Public addresses only      | `http.py` `PublicOnlyBackend`, `apply/proxy.py`, `_Guard`     | SSRF: requests or redirects to loopback, private, link-local or metadata addresses                                                                    |
| HTTP host denylist         | `http.py` `PoliteTransport`                                   | any backend request (or redirect) to LinkedIn, Handshake, Indeed or Hiring Cafe                                                                       |
| Browser proxy              | `apply/proxy.py` `PublicOnlyProxy`, `PROXIED_ONLY_ARGS`       | redirects, WebSockets and Chromium's own fetches to private addresses or those hosts; WebRTC UDP and QUIC are off so nothing skips it                 |
| Browser DNS block          | `apply/browser.py` `--host-resolver-rules`                    | an extra layer: Chromium-internal requests to those hosts fail DNS                                                                                    |
| Browser route block        | `apply/browser.py` `_Guard`                                   | page requests to those hosts; service workers are disabled so they can't bypass it                                                                    |
| Discovery and fetch checks | `ats/discovery/`, `network/fetch.py`, `services/contacts.py`  | following a denylisted link found on a careers or team page                                                                                           |
| Copilot is user-driven     | `extension/src/popup`, `extension/src/page`                   | any action without a click; never clicks submit, next or send                                                                                         |
| Review gate                | `domain/applications.py`, `services/workflow.py`              | reaching `approved` without a review                                                                                                                  |
| Refill check               | `services/applying/refilling.py` `_refill_problems`           | submitting a form that differs from the approved one                                                                                                  |
| Dry run                    | `TEKY_APPLY_DRY_RUN` (default on)                             | the final submit click                                                                                                                                |
| Single click and send      | `applied_at`, `send_claimed_at`, `max_tries=1`                | double submits or double sends after a crash                                                                                                          |
| Daily caps                 | `preferences.yaml` `daily_caps`                               | runaway volume; enforced under an advisory lock                                                                                                       |
| Send window and pacing     | `network/schedule.py`                                         | bursts of email outside working hours                                                                                                                 |
| Untrusted-text fencing     | `llm/untrusted.py`                                            | instructions inside postings, emails or pages steering the model                                                                                      |
| Schema-only LLM output     | `llm/claude.py` `structured()`                                | model output doing anything but returning data; no tools are offered                                                                                  |
| Truthfulness guard         | `resume/verify.py`, `network/drafting.py`                     | claims the master resume doesn't support                                                                                                              |
| PDF read-back              | `resume/pdf.py`                                               | a resume whose text an ATS parser can't read                                                                                                          |
| Frozen recipient           | `outreach_drafts.to_email`                                    | sending to an address the reviewer never saw                                                                                                          |
| No mail server probing     | `network/email.py`                                            | SMTP verification; only DNS MX and optionally Hunter are used                                                                                         |
| Host check                 | `api/app.py` `TrustedHostMiddleware`, CORS, `127.0.0.1` binds | DNS rebinding and other machines calling the API; hosted, only `TEKY_ALLOWED_HOSTS` besides localhost                                                 |
| Access guard               | `api/access.py` `AccessGuard`, `TEKY_ACCESS_*`                | any hosted request without a valid Cloudflare Access token; service tokens work only on the extension's routes (the harness's only on `/api/harness`) |
| Same-origin writes         | `api/security.py` `SameOrigin`                                | cross-site form posts and other origins acting on the API                                                                                             |
| Security headers           | `api/security.py`                                             | sniffing, referrer leaks and framing by anything but the dashboard                                                                                    |
| Artifact path confinement  | `api/files.py`                                                | serving a file outside `TEKY_ARTIFACTS_DIR` from a stored path                                                                                        |
| Log redaction              | `redaction.py`                                                | tokens and keys in logs and tracebacks                                                                                                                |
| Demo mode                  | `config.py`, `http.py`, `llm/demo.py`                         | a demo touching Gmail, the LLM, the network or real personal files                                                                                    |
| Token encryption           | `ingest/tokens.py`, `teky secrets rotate`                     | a readable Gmail refresh token in a database dump                                                                                                     |
| Repo hygiene               | `scripts/check-forbidden-files.sh`, gitleaks, `.gitignore`    | local-only files, personal files (`.env`, `profile.yaml`, `master.yaml`) and secrets in git                                                           |
