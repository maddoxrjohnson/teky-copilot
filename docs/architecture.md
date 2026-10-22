# Architecture

Teky is one Python package (`backend/src/teky`) run as two processes, an API and an arq worker, plus
a Next.js dashboard and a Chrome extension that both talk only to the API. Postgres holds all state.
Redis is only the job queue, so anything in it can be lost and rebuilt from the database.

## Modules

| Package          | What it holds                                                                                                                                                                                                                                                        |
| ---------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `domain/`        | Enums, the application and outreach state machines, job and contact normalization. No I/O.                                                                                                                                                                           |
| `db/`            | SQLAlchemy 2 models. Relationships are `lazy="raise"`, since lazy loads can't run under asyncio, so every load is explicit.                                                                                                                                          |
| `services/`      | The pipeline, one module per step: `ingestion`, `scoring`, `tailoring`, `applying`, `copilot`, `contacts`, `suggestions`, `outreach`, `notifications`, plus `workflow` (the only place statuses change) and `demo`.                                                  |
| `ingest/`        | Gmail client and OAuth, the encrypted token store, per-platform alert parsers and the LLM fallback extractor.                                                                                                                                                        |
| `ats/`           | Board clients for Greenhouse, Lever, Ashby, Workday and SmartRecruiters; discovery of a company's board from its careers page or slug guesses; the resolver that matches a listing to a posting.                                                                     |
| `resume/`        | The master resume model, requirement extraction, tailoring, the truthfulness guard, LaTeX rendering, Tectonic compiling, the one-page fit loop and PDF text read-back.                                                                                               |
| `apply/`         | The Playwright browser guard, form field extraction, answer mapping, escalation rules, and per-ATS adapters (Greenhouse, Lever, Ashby, generic, and Workday, which signs in with a stored account and fills its wizard page by page).                                |
| `network/`       | Contact discovery from team pages, GitHub and Brave Search; role classification; email pattern inference with an MX check and optional Hunter verification; outreach drafting and its checks; send-slot scheduling.                                                  |
| `llm/`           | A small `LLM` protocol with one method, `structured()`, which returns a validated Pydantic model. `AnthropicLLM` implements it with prompt caching on system prompts, `FakeLLM` serves tests and `DemoLLM` demo mode. `untrusted.py` fences outside text in prompts. |
| `api/`           | FastAPI routes under `/api`, Pydantic response schemas, cursor pagination and error mapping.                                                                                                                                                                         |
| `worker/`        | arq task functions and the cron schedule, plus enqueue helpers with deterministic job ids.                                                                                                                                                                           |
| `http.py`        | The shared `httpx` client: per-host token-bucket rate limit, retries with backoff and `Retry-After`, and the platform denylist.                                                                                                                                      |
| `observability/` | Prometheus counters and histograms, the request metrics middleware, and OpenTelemetry tracing setup.                                                                                                                                                                 |
| `redaction.py`   | The structlog processor that blanks secret-looking keys and values in every log line.                                                                                                                                                                                |
| `config.py`      | Every setting, read from `TEKY_*` environment variables or `.env`.                                                                                                                                                                                                   |

## Data model

```mermaid
erDiagram
    companies ||--o{ jobs : posts
    companies ||--o{ contacts : employs
    jobs ||--|{ job_sources : "seen on"
    jobs ||--o| applications : "applied to by"
    jobs ||--o{ resume_versions : "tailored for"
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

## Job pipeline

`ingest` runs on a cron (every `TEKY_INGEST_INTERVAL_MINUTES`, plus up to
`TEKY_INGEST_JITTER_SECONDS` of random delay) or on demand through `POST /api/ingest/run`. A
Postgres advisory lock keeps two runs from overlapping.

```mermaid
flowchart TD
    A[Gmail: label:teky-alerts newer_than:14d] --> B{Parser for the sender?}
    B -- linkedin.com, joinhandshake.com,<br/>indeed.com, hiring.cafe --> C[Platform parser]
    B -- recognized but unparsed --> D[LLM fallback extractor]
    C --> E[JobPosting]
    D --> E
    E --> F[Upsert job by dedupe key<br/>company + title + location]
    F --> G[Find company ATS board<br/>careers page, slug guesses]
    G --> H{Resolver match<br/>above 0.82?}
    H -- yes --> I[Link to ATS posting,<br/>merge duplicates]
    H -- no --> J[Platform-only job]
    I --> K[Prefilter: excluded keywords,<br/>locations]
    J --> K
    K -- rejected --> X[fit_score 0, kept for the record]
    K -- passes --> L[LLM fit score]
    L -- no description --> W[Provisional score,<br/>needs description]
    W -- pasted, or sent by the extension --> L
    L -- below min_fit_score --> Y[Kept, not applied]
    L -- passes, under the daily cap --> M[Application<br/>channel ats or copilot<br/>status matched]
    M --> N[enqueue tailor]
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
`TEKY_REAPPLY_AFTER_REJECTION_DAYS` (30) after one the company turned down. Applications the user
sent without Teky come in hourly from their confirmation emails: a regex prefilter, then one fast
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

| Task                                                                                           | When                                 | Notes                                                                |
| ---------------------------------------------------------------------------------------------- | ------------------------------------ | -------------------------------------------------------------------- |
| `ingest`                                                                                       | every 30 min by default, with jitter | advisory lock; also on demand                                        |
| `sweep_applications`                                                                           | every 10 min                         | re-queues lost prepare and submit jobs, recovers stuck submits       |
| `dispatch_notifications`                                                                       | every minute                         | outbox, one try per run                                              |
| `send_outreach`                                                                                | every 5 min                          | one try; never retried automatically                                 |
| `track_outreach`                                                                               | every 15 min                         | schedules approved email, reads threads, drafts follow-ups           |
| `daily_digest`                                                                                 | hourly                               | writes the digest once, at the digest hour                           |
| `tailor`, `prepare_application`, `submit_application`, `discover_contacts`, `suggest_outreach` | queued                               | each with a deadline below its arq timeout, so failures are recorded |

## Safety controls

| Control                    | Where                                                          | What it stops                                                                      |
| -------------------------- | -------------------------------------------------------------- | ---------------------------------------------------------------------------------- |
| Public addresses only      | `http.py` `PublicOnlyBackend`, `apply/browser.py` `_Guard`     | SSRF: requests or redirects to loopback, private, link-local or metadata addresses |
| HTTP host denylist         | `http.py` `PoliteTransport`                                    | any backend request (or redirect) to LinkedIn, Handshake, Indeed or Hiring Cafe    |
| Browser DNS block          | `apply/browser.py` `--host-resolver-rules`                     | Chromium-internal redirects to those hosts, which skip Playwright routes           |
| Browser route block        | `apply/browser.py` `_Guard`                                    | page requests to those hosts; service workers are disabled so they can't bypass it |
| Discovery and fetch checks | `ats/discovery.py`, `network/fetch.py`, `services/contacts.py` | following a denylisted link found on a careers or team page                        |
| Copilot is user-driven     | `extension/src/popup`, `extension/src/page`                    | any action without a click; never clicks submit, next or send                      |
| Review gate                | `domain/applications.py`, `services/workflow.py`               | reaching `approved` without a review                                               |
| Refill check               | `services/applying.py` `_refill_problems`                      | submitting a form that differs from the approved one                               |
| Dry run                    | `TEKY_APPLY_DRY_RUN` (default on)                              | the final submit click                                                             |
| Single click and send      | `applied_at`, `send_claimed_at`, `max_tries=1`                 | double submits or double sends after a crash                                       |
| Daily caps                 | `preferences.yaml` `daily_caps`                                | runaway volume; enforced under an advisory lock                                    |
| Send window and pacing     | `network/schedule.py`                                          | bursts of email outside working hours                                              |
| Untrusted-text fencing     | `llm/untrusted.py`                                             | instructions inside postings, emails or pages steering the model                   |
| Schema-only LLM output     | `llm/claude.py` `structured()`                                 | model output doing anything but returning data; no tools are offered               |
| Truthfulness guard         | `resume/verify.py`, `network/drafting.py`                      | claims the master resume doesn't support                                           |
| PDF read-back              | `resume/pdf.py`                                                | a resume whose text an ATS parser can't read                                       |
| Frozen recipient           | `outreach_drafts.to_email`                                     | sending to an address the reviewer never saw                                       |
| No mail server probing     | `network/email.py`                                             | SMTP verification; only DNS MX and optionally Hunter are used                      |
| Localhost only             | `api/app.py` `TrustedHostMiddleware`, CORS, `127.0.0.1` binds  | DNS rebinding and other machines calling the API                                   |
| Same-origin writes         | `api/security.py` `SameOrigin`                                 | cross-site form posts and other origins acting on the API                          |
| Security headers           | `api/security.py`                                              | sniffing, referrer leaks and framing by anything but the dashboard                 |
| Artifact path confinement  | `api/files.py`                                                 | serving a file outside `TEKY_ARTIFACTS_DIR` from a stored path                     |
| Log redaction              | `redaction.py`                                                 | tokens and keys in logs and tracebacks                                             |
| Demo mode                  | `config.py`, `http.py`, `llm/demo.py`                          | a demo touching Gmail, the LLM, the network or real personal files                 |
| Token encryption           | `ingest/tokens.py`, `teky secrets rotate`                      | a readable Gmail refresh token in a database dump                                  |
| Repo hygiene               | `scripts/check-forbidden-files.sh`, gitleaks, `.gitignore`     | notes, personal files (`.env`, `profile.yaml`, `master.yaml`) and secrets in git   |
