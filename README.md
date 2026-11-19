# Teky

Teky is a self-hosted job search assistant. It reads the job alerts you already get by email, finds
each posting on the company's own applicant tracking system, scores how well it fits, tailors a
one-page LaTeX resume without inventing anything, fills out the application, and drafts outreach to
people at the company. Nothing is submitted or sent until you approve it in a review dashboard, and
Teky never automates LinkedIn, Handshake, Indeed or Hiring Cafe.

![Review queue](docs/images/review-queue.png)

## What it does

1. **Ingest.** Every 30 minutes the worker reads job-alert emails from one Gmail label
   (`teky-alerts`). Per-platform parsers handle LinkedIn, Handshake, Indeed and Hiring Cafe alerts,
   with an LLM fallback for layouts they don't recognize.
2. **Resolve.** Each listing is matched to the company's own posting through public ATS APIs
   (Greenhouse, Lever, Ashby, Workday, SmartRecruiters) by fuzzy title, location and recency. A
   listing seen on several platforms is merged into one job.
3. **Score.** Keyword and location filters from `preferences.yaml` reject obvious misses before any
   LLM call. The rest get an LLM fit score against your preferences and resume, and only jobs at or
   above `min_fit_score` become applications. A job known only from an alert has no description,
   so it gets a provisional score from its title, company and location and waits under **Needs
   description** on the Jobs page. Paste the description there, or open the listing and click
   **Send this job to Teky** in the extension; Teky rescores it and applies if it clears the bar.
   Sending a listing Teky never saw adds the job, and a job you send is applied to even under the
   bar. On LinkedIn the extension also reads the Apply button: Easy Apply stays with you and the
   copilot, while an external Apply sends Teky to the company's ATS. If Teky can't find it there,
   click Apply and send the company's page too.
4. **Tailor.** An LLM picks and rephrases facts from your master resume for the posting. A verifier
   checks every rewrite, Tectonic compiles the result, and the lowest-ranked bullets are dropped
   until it fits on one page.
5. **Apply (ATS jobs).** Playwright opens the form, fills it from `profile.yaml`, the resume and an
   answer bank, takes a screenshot, and stops. You review the resume diff and every answer. After
   approval a second job refills the form, checks it still matches what you approved, and submits
   it. Dry run is on by default, so that last click is skipped until you turn it off.
6. **Copilot (platform-only jobs).** When a job exists only on LinkedIn, Handshake or Indeed, a
   Chrome extension fills the form you have open in your own browser. You press submit. The same
   extension sends a listing's description to Teky when you click its button on that listing.
7. **Network.** For applied jobs Teky finds recruiters, hiring managers, engineers and alumni from
   the company's team pages, GitHub and (optionally) Brave Search, guesses addresses from the
   domain's pattern, and drafts short emails and LinkedIn notes that only cite resume facts.
8. **Send and track.** Approved emails go out from your Gmail as plain text on weekdays, at jittered
   times in working hours, under a daily cap. Replies and bounces are picked up from the thread, and
   an unanswered email gets at most one follow-up draft, which also needs approval.
9. **Notify.** Anything that needs you (a CAPTCHA, an unanswerable question, a reply) lands in the
   review queue and in your inbox, plus a daily digest. Alerts that come in close together share
   one email (`TEKY_NOTIFY_BATCH_MINUTES`, 10 by default).
10. **Measure.** An analytics page shows the funnel from discovered to heard back, response rates by
    platform, and time to hear back. Interviews, offers and rejections are recorded by hand on each
    application. Applications you sent yourself are picked up hourly from their "thanks for
    applying" emails and count too.

## Platform safety

LinkedIn, Handshake, Indeed and Hiring Cafe forbid automated access in their terms, so Teky is built
to never contact them:

- **Job data comes from your inbox.** Alerts are emails the platforms send you. Teky reads them
  through the Gmail API and never logs in to or scrapes the platform.
- **Applications go to the company.** Postings are resolved to Greenhouse, Lever, Ashby, Workday or
  SmartRecruiters through their public job-board APIs, and forms are filled there.
- **Platform-only jobs are yours to submit.** The copilot extension runs only when you click it,
  only on the page you already opened, and never presses submit, next or send. The one click it
  makes is on a radio or checkbox option, because React-controlled inputs only register a click.
- **A host denylist is enforced at two layers.** Every request to a URL Teky found or built (ATS
  boards, careers and team pages, GitHub, Brave, Hunter) goes through one `httpx` transport that
  refuses denylisted hosts, redirects included
  ([`backend/src/teky/http.py`](backend/src/teky/http.py)). The Gmail and Anthropic SDKs only talk
  to their own fixed APIs. Chromium follows redirects without
  consulting Playwright's routes, so the browser is also launched with `--host-resolver-rules` that
  make the same hosts fail DNS, and every context aborts them through a route as well
  ([`backend/src/teky/apply/browser.py`](backend/src/teky/apply/browser.py)). Indeed is blocked
  under every country domain.
- **LinkedIn URLs are data only.** A contact's profile URL is stored so you can open it. The copilot
  inserts an approved note into LinkedIn's own dialog, and you press send.

## Human in the loop

Every application and every outreach message passes through the review queue. The state machines in
[`backend/src/teky/domain/`](backend/src/teky/domain/) only reach `approved` through a review, and a
review item is opened or dismissed in the same transaction as the move that calls for it.

- **Two-stage apply.** Prepare fills and screenshots the form without submitting it. Submit runs
  only after approval, refills the form with exactly the approved answers, and hands it to a person
  instead if the form changed, a required field is unanswered, or a CAPTCHA or login wall shows up.
  Workday needs an account per company: Teky makes one with your profile email and a generated
  password (encrypted with `TEKY_SECRET_KEY`, viewable under Settings), confirms it from the
  emailed link, then fills the wizard page by page up to Review. Submit is clicked only from Review,
  after approval.
- **At most one click.** `applied_at` (and `send_claimed_at` for email) is committed just before the
  submit or send, and those jobs run with a single try, so a crashed worker can never submit or send
  twice. A submit interrupted halfway is handed to a person.
- **Dry run by default.** With `TEKY_APPLY_DRY_RUN=true` an approved application is refilled and
  checked, then comes back as `needs_human` with "dry run: ready to submit".
- **Caps and pacing.** Daily caps on applications and emails, a working-hours send window, and a
  minimum gap between sends, all in `preferences.yaml`.

## Truthfulness guard

The master resume ([`resume/example.yaml`](resume/example.yaml)) is a list of facts with stable ids.
Tailoring may select, reorder and reword facts; it may not add to them. Each rewrite passes two
layers before it reaches the page:

1. **Deterministic checks**
   ([`backend/src/teky/resume/verify.py`](backend/src/teky/resume/verify.py)) flag numbers,
   technologies, scope or ownership words ("led", "architected") and negations that aren't in the
   source fact, content borrowed from a different fact, and big length changes.
2. **An LLM judge** sees each rewrite next to its source fact and rejects scope inflation, changed
   ownership, new outcomes and new details. When in doubt it rejects.

Violations go back to the model for a retry. A rewrite that still fails is reverted to the fact's
original wording, and the dashboard marks each bullet as kept, rewritten or reverted with the
reason. After compiling, the PDF's text is read back to make sure every bullet survives text
extraction the way an ATS parser would see it. Outreach drafts follow the same rule: each one cites
the fact ids it draws on, and claims, employers or technologies outside those facts send it back for
a retry, with anything still flagged shown on the review item.

![Application workspace with the resume diff](docs/images/application-diff.png)

## Architecture

```mermaid
flowchart TB
    you((You))
    subgraph clients[Your browser]
        web[Next.js dashboard]
        ext[Copilot extension]
    end
    subgraph teky[Teky, on your machine]
        api[FastAPI]
        redis[(Redis queue)]
        worker[arq worker<br/>cron + jobs]
        pg[(Postgres)]
        browser[Playwright Chromium<br/>host denylist]
        tex[Tectonic]
    end
    subgraph outside[Outside services]
        gmail[Gmail<br/>alerts in, approved mail out]
        ats[Public ATS APIs<br/>Greenhouse, Lever, Ashby,<br/>Workday, SmartRecruiters]
        forms[Company ATS forms]
        claude[Anthropic Claude]
        sources[Team pages, GitHub,<br/>Brave Search, Hunter]
    end

    you --> web & ext
    web -- review, approve --> api
    ext -- packet, answers --> api
    api <--> pg
    api -- enqueue --> redis --> worker
    worker <--> pg
    worker --> tex
    worker --> browser -- prepare, submit --> forms
    worker <-- read alerts, send --> gmail
    worker -- resolve postings --> ats
    worker -- score, tailor, draft --> claude
    worker -- find people --> sources
```

### Application lifecycle

The edges are exactly `APPLICATION_TRANSITIONS` in
[`backend/src/teky/domain/applications.py`](backend/src/teky/domain/applications.py); any other move
raises `InvalidTransition`. Labels note what usually drives each move.

```mermaid
stateDiagram-v2
    [*] --> discovered
    discovered --> matched: fit score passes
    discovered --> needs_human
    discovered --> rejected
    matched --> tailored: resume verified and compiled
    matched --> needs_human
    matched --> rejected
    tailored --> pending_review: form prepared, or copilot packet ready
    tailored --> needs_human
    tailored --> rejected
    pending_review --> approved: you approve
    pending_review --> rejected: you reject
    pending_review --> tailored: sent back for re-tailoring
    approved --> submitting
    approved --> rejected
    submitting --> submitted: confirmation seen
    submitting --> needs_human: blocker, mismatch or dry run
    submitting --> failed
    needs_human --> tailored
    needs_human --> pending_review
    needs_human --> approved
    needs_human --> rejected
    needs_human --> failed
    failed --> pending_review
    failed --> rejected
    submitted --> withdrawn
    rejected --> [*]
    withdrawn --> [*]
```

Outreach has a machine of its own
(`draft → pending_review → approved → scheduled → sending → sent → replied | bounced`).
[docs/architecture.md](docs/architecture.md) covers the modules, the data model, the apply and
outreach sequences, the notification outbox and a table of every safety control.

## Security

The API has no login, so it only listens on localhost, rejects other `Host` headers, and refuses
browser requests from any origin but the dashboard (and the extension on its own routes), so a page
you visit can't post a form to it. Outbound requests check the address they actually connect to
and refuse private, loopback and link-local ones on every redirect hop, and the form-filling browser
refuses private addresses too. Text from postings, emails and web pages is fenced as untrusted data in prompts, the
model can only return schema-checked JSON (no tools), and everything it produces passes a check and
your review before it leaves the machine. Logs redact secrets, and the Gmail token is encrypted at
rest (`teky secrets rotate` re-encrypts it under a new key). The threat model is in
[SECURITY.md](SECURITY.md).

## Observability

- **Logs:** structlog, JSON with `TEKY_LOG_JSON=true`.
- **Metrics:** Prometheus at `/metrics` on the API and on port 9101 for the worker
  (`TEKY_WORKER_METRICS_PORT`, 0 turns it off): request latency, task durations, LLM calls, tokens
  and estimated cost, state transitions, ingest counts and blocked-host hits.
- **Traces:** OpenTelemetry over OTLP/HTTP when `TEKY_OTEL_ENDPOINT` is set.
  `docker compose --profile observability up` starts Jaeger (UI on <http://localhost:16686>); set
  `TEKY_OTEL_ENDPOINT=http://localhost:4318` for a native API and worker.

![Analytics page](docs/images/analytics.png)

## Tech stack

| Layer     | Tools                                                                       |
| --------- | --------------------------------------------------------------------------- |
| API       | Python 3.13, FastAPI, Pydantic, SQLAlchemy 2 (async), Alembic, structlog    |
| Worker    | arq on Redis (cron schedules plus one-off jobs)                             |
| Data      | Postgres 17                                                                 |
| Browser   | Playwright (Chromium) for ATS forms                                         |
| Resume    | YAML master resume, Jinja2 LaTeX template, Tectonic, pypdf                  |
| LLM       | Anthropic Claude: Sonnet to write and judge, Haiku to extract and score     |
| Dashboard | Next.js 16, React, TypeScript, TanStack Query, shadcn/ui, Tailwind          |
| API types | `openapi-fetch`, typed from the committed OpenAPI snapshot                  |
| Extension | Chrome MV3, TypeScript, esbuild                                             |
| Tooling   | uv, pnpm, ruff, mypy `--strict`, pytest, Vitest, Playwright, GitHub Actions |

## Quick start (demo)

The demo runs on fictional data (an invented applicant, companies and contacts) with Gmail, the LLM,
outbound HTTP and the browser all switched off, so you can click through the review queue, the
resume diff, the outreach editor and analytics without any keys:

```sh
docker compose -f compose.demo.yaml up --build
```

Then open <http://localhost:3000>. It uses a database volume of its own and reads no `.env`.

Without Docker for the app itself:

```sh
docker compose up -d postgres redis
(cd backend && uv sync && uv run teky demo)   # migrates and seeds a separate teky_demo database
(cd web && pnpm install && pnpm dev)          # in a second terminal
```

## Setup

Prerequisites: Docker, [uv](https://docs.astral.sh/uv/), Node 22 with pnpm, and Chrome for the
extension.

1. **Services and config files.**

   ```sh
   docker compose up -d postgres redis
   cp .env.example .env
   cp preferences.example.yaml preferences.yaml   # roles, filters, caps, timezone
   cp profile.example.yaml profile.yaml           # what application forms are filled from
   cp resume/example.yaml resume/master.yaml      # your facts; keep the ids stable
   scripts/install-tectonic.sh
   ```

   `.env`, `preferences.yaml`, `profile.yaml`, `resume/master.yaml` and `secrets/` are all
   gitignored.

2. **Keys in `.env`.**
   - `TEKY_ANTHROPIC_API_KEY` is needed for scoring, tailoring and drafting. Without it the
     Anthropic SDK falls back to `ANTHROPIC_API_KEY`.
   - `TEKY_SECRET_KEY` encrypts the stored Gmail token and the passwords of the Workday accounts
     Teky makes. Generate one with
     `python -c 'import secrets; print(secrets.token_urlsafe(32))'`.

3. **Database and Gmail.** Create a Desktop OAuth client in Google Cloud, save it as
   `secrets/google_client.json`, and set up your job alerts with a Gmail filter that labels them
   `teky-alerts`. The token is stored in Postgres, so migrate first, then connect the account:

   ```sh
   cd backend
   uv sync && uv run playwright install chromium
   uv run alembic upgrade head
   uv run teky auth gmail
   ```

   Every step is in [docs/setup-gmail.md](docs/setup-gmail.md). The backend reads the `.env` at the
   repo root from any directory.

4. **Run it.** From the repo root:

   ```sh
   (cd backend && uv run teky serve)                            # API on :8000, docs at /docs
   (cd backend && uv run arq teky.worker.main.WorkerSettings)   # in a second terminal
   (cd web && pnpm install && pnpm dev)                         # dashboard on :3000
   ```

5. **Copilot extension (optional).** A Docker-built dashboard serves the zip under Settings →
   Copilot extension; unzip it to a folder you keep. With `pnpm dev` there is no zip, so run
   `pnpm install && pnpm build` in `extension/` and use `extension/dist`. Open
   `chrome://extensions`, turn on Developer mode, choose **Load unpacked** and pick that folder.
   Click **Pair the extension** under Settings and paste the connection code into the
   extension's settings.

   To update, unzip the new zip over that same folder, replacing its files, and click the reload
   arrow on Teky Copilot in `chrome://extensions`. Keep one folder, so Chrome never has two
   copies. The extension and Settings both say when a newer version is out; bump `"version"` in
   `extension/public/manifest.json` with every change under `extension/src` or
   `extension/public` (the pre-push check insists).

   Upgrading from a version that made applications for jobs with no description? Run
   `uv run teky repair platform-applications` in `backend/` once: it withdraws those (they never
   reached anyone) and puts their jobs back under Needs description. Running it again does nothing.

6. **When you trust it.** Set `TEKY_APPLY_DRY_RUN=false` to let approved applications actually
   submit. `TEKY_APPLY_HEADLESS=false` shows the browser while it works.

Optional keys each turn one source on, and Settings in the dashboard shows which are set:
`TEKY_BRAVE_API_KEY` (web search for people), `TEKY_GITHUB_TOKEN` (higher GitHub rate limit) and
`TEKY_HUNTER_API_KEY` (email patterns and verification; mail servers are never probed directly).
`TEKY_NOTIFY_EMAIL` changes where notifications go (by default, the email in `profile.yaml`). Every
setting is in [`backend/src/teky/config.py`](backend/src/teky/config.py) and takes the `TEKY_`
prefix.

## Development

```sh
docker compose up -d postgres redis

cd backend
uv sync
uv run ruff format . && uv run ruff check . && uv run mypy
TEKY_TEST_DB=1 uv run pytest -q        # Postgres-backed tests skip without TEKY_TEST_DB
uv run teky serve --reload
uv run teky demo                       # API on fictional data in its own database
uv run teky render-resume | tectonic -X compile -   # preview the full master resume

cd ../web
pnpm install
pnpm dev
pnpm format && pnpm lint && pnpm typecheck && pnpm test && pnpm build
pnpm e2e                               # Playwright against a freshly seeded API on :8100

cd ../extension
pnpm install
pnpm format:check && pnpm lint && pnpm typecheck && pnpm test && pnpm build
pnpm e2e                               # loads dist/ into Chromium against synthetic board pages
```

The dashboard's API types come from `web/openapi.json`. After changing an API schema, run
`scripts/check-openapi.sh --write && (cd web && pnpm gen:api)`. CI fails when the snapshot drifts.

Tests use fakes for the LLM and Gmail, `respx` for HTTP, and fixture pages for ATS boards and forms.
Browser tests drive a real Chromium and resume tests compile real LaTeX; both skip when the tool is
missing, and `TEKY_REQUIRE_BROWSER=1` turns a missing browser into a failure, as in CI.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs on a self-hosted runner, never on
GitHub's paid machines. Every push to `main` or a `queue/` branch runs `scripts/ci-local.sh` on the
pushed commits; a nightly run, or one started by hand, runs `--full`. CodeQL and the standalone
`pip-audit`/`pnpm audit` workflows start only by hand.

### Local CI

[`scripts/ci-local.sh`](scripts/ci-local.sh) runs the CI jobs that the changed files call for, by
default the working tree and commits since `origin/main` (or pass a range such as `HEAD~3`). It
prints its plan first and exits nonzero if any check fails. Postgres has to be running, and the
backend tests use `<name>_test`, derived from `TEKY_DATABASE_URL` in `.env` with the database
renamed to `teky_fix` (set `TEKY_CI_DB` for another name). A worktree uses the main checkout's
`.env`; one at `.claude/worktrees/<name>` adds the name to its test and e2e databases, so
parallel checkouts never share one. Only one test run goes at a time on a machine: `ci-local.sh`
and plain `pytest` both wait on `~/.cache/teky/test.lock` and say who holds it.

```sh
scripts/ci-local.sh --plan     # what would run, and why
scripts/ci-local.sh            # changed areas; full backend suite only for conftest, config, migrations
scripts/ci-local.sh --fast     # pre-push: lint, types, tests minus browser/LaTeX ones (a few minutes)
scripts/ci-local.sh --full     # everything: full suite, builds, both e2e suites, audits, images
```

A backend change runs ruff, mypy, the OpenAPI drift check and the test packages for the code it
touched (`src/teky/apply` runs `tests/apply`, `services` runs `tests/services` and `tests/api`).
Web and extension changes run `format:check`, `lint`, `typecheck`, `test` and both e2e suites;
builds wait for `--full`. CodeQL has no local equivalent.

`pre-commit install` also installs a pre-push hook that runs `--fast` on the commits being pushed.
In an emergency, `git push --no-verify` skips it. Changes reach `main` through the merge queue
below.

### Landing on main

[`scripts/land.sh`](scripts/land.sh) is the merge queue. From a worktree branch (or `main` with
local commits) it takes a machine-wide push lock, rebases on `origin/main`, pushes the result to
`queue/<branch>` and waits for the self-hosted runner to pass CI on that exact sha. Only then does
it fast-forward `main` and delete the queue branch. A conflict, a failed run or `main` moving
outside the queue leaves `main` alone. CI skips the push to `main` that follows, and so does the
pre-push hook, because both see a successful run for that sha.

## Project layout

```text
backend/
  src/teky/
    api/          FastAPI app, routes, schemas
    worker/       arq tasks and the cron schedule
    domain/       enums and state machines, no I/O
    services/     pipeline steps: ingestion, scoring, tailoring, applying, outreach, ...
    ingest/       Gmail client, per-platform alert parsers, LLM fallback
    ats/          ATS board clients, company board discovery, posting resolver
    resume/       master resume model, tailoring, truthfulness guard, LaTeX, one-page fit
    apply/        Playwright browser guard, form extraction, answers, per-ATS adapters
    network/      contact discovery, email inference, outreach drafting, send scheduling
    llm/          Anthropic client, untrusted-text fencing, the demo stand-in and a fake for tests
    db/           SQLAlchemy models, sessions and advisory lock keys
    observability/  Prometheus metrics and OpenTelemetry tracing
    http.py       rate-limited HTTP client with the platform denylist and private-address guard
    redaction.py  log scrubbing for secrets
  migrations/     Alembic
  tests/
web/              Next.js dashboard
extension/        Chrome MV3 copilot
resume/           example master resume and the LaTeX template
docs/             architecture and Gmail setup
scripts/          Tectonic install, OpenAPI snapshot check, e2e API, a check that keeps notes and
                  personal files out of git
```

## Design decisions

- **Alert emails instead of scraping.** Coverage depends on what the platforms choose to email, and
  alert layouts change without notice. In exchange there is no ToS exposure, no login to keep alive,
  and nothing to get rate limited or banned.
- **Postgres is the source of truth, Redis only a queue.** Queued jobs have deterministic ids, so a
  second enqueue is a no-op, and a sweep every ten minutes re-enqueues whatever a lost job left
  behind. Losing Redis loses no work.
- **Explicit state machines.** Every status change goes through one function that checks the
  transition, records an event and syncs the review queue. That's more ceremony than setting a
  column, but it makes the gates auditable and easy to test.
- **Slow work outside transactions.** LLM calls, compiles and browser sessions run with no
  transaction open, and their result is written back only if the application hasn't moved on in the
  meantime.
- **Facts, not prose, for the resume.** Keeping the master resume as facts with ids makes the
  truthfulness check tractable and lets the dashboard diff every version against its source. The
  cost is a stiffer authoring format than a Word document.
- **Revert instead of trust.** A rewrite that fails either guard layer goes back to the fact's own
  wording. False positives cost some tailoring, and that's the intended trade.
- **Single user, local only.** There are no accounts. The API refuses any Host header but localhost
  (against DNS rebinding), and the extension authenticates with a pairing token whose hash is all
  the database keeps.

## Limitations and roadmap

- Alert parsers are tuned against a handful of real emails per platform. When a template changes,
  messages fall back to the LLM extractor, which is slower and can miss fields.
- Workday is supported through Apply Manually only. Its multi-level "How did you hear about us?"
  lists, and verification emails that arrive through a click-tracking link, still go to a person.
  iCIMS, Taleo and other ATSs get only the generic form adapter.
- One user per install. Run locally it has no auth beyond listening on localhost; on a server it
  sits behind Cloudflare Access ([`deploy/README.md`](deploy/README.md)).
- `docker compose up` runs the whole stack once `profile.yaml` and `preferences.yaml` exist (it
  refuses to start without them), but `teky auth gmail` opens a browser for consent, so run it
  natively once before the containers take over.
- The HTTP client connects only to the address it checked, but Chromium resolves names itself, so
  the browser's private-address check can't rule out a name that changes its answer in between.
  The API's origin check is what keeps such a page from doing anything there.

## Contributing

This is a personal project, but issues and pull requests are welcome. Keep changes small, run the
checks under [Development](#development) for whatever you touched, and include tests. Never commit
real personal data: the examples use a fictional applicant, and anything personal belongs in the
gitignored files listed under [Setup](#setup).

## License

[PolyForm Noncommercial 1.0.0](LICENSE)
