# Teky

Teky is a human-in-the-loop job application co-pilot. It finds jobs, links each one to the
company's own applicant tracking system (ATS), scores the fit, tailors a one-page resume without
inventing anything, fills the application form in a real browser, and then stops before Submit so a
person can review it. Nothing is submitted until that person approves it.

I built it for my own job search and run it every day, alongside a second hosted copy for another
user. This page is the overview. The full feature guide, setup and self-hosting instructions are in
[docs/self-hosting.md](docs/self-hosting.md).

![Review queue](docs/images/review-queue.png)

## What it does

- **Finds jobs.** It reads job-alert emails from a Gmail label, polls the job boards of companies on
  a watchlist, reads public new-grad and internship lists (GitHub lists, Jobicy) and searches
  Adzuna's API.
- **Links them to the ATS.** Each listing is matched to the company's own posting through public
  APIs: Greenhouse, Lever, Ashby, Workday, SmartRecruiters, iCIMS, SuccessFactors, Taleo and
  Oracle. A job seen in several places becomes one job.
- **Scores the fit.** New listings from company boards and job lists first get a cheap, batched
  title check on a fast model. Keyword and location filters then drop obvious misses without an
  LLM call, and the rest get an LLM fit score against the preferences and resume.
- **Tailors the resume, truthfully.** An LLM selects and rewords facts from a master resume. Every
  rewrite then passes deterministic checks (numbers, technologies, ownership words, borrowed
  content) and an LLM judge; anything that still fails reverts to the original wording. The LaTeX is
  compiled with Tectonic and trimmed to one page.
- **Fills the form and stops.** Playwright fills the ATS form from the profile, the resume and an
  answer bank, takes a screenshot and stops. After approval a second job refills it, checks it still
  matches what was approved, and only then may click Submit. Dry run is on by default.
- **Copilot extension.** For jobs that only exist on LinkedIn, Handshake or Indeed, a Chrome
  extension types answers into the text fields of the form already open in the user's own browser.
  Every choice and every button, Submit included, is left to the user. It also sends a listing's
  description to Teky with one click.

What it never does: fetch or automate LinkedIn, Indeed, Handshake or Hiring Cafe (a host denylist
is enforced in the HTTP client and again in the browser), solve a CAPTCHA, or rush a form. Job data
from those platforms only arrives as the alert emails they send or as a listing the user sends from
their own browser with the extension; Teky never contacts those sites. The browser keeps human
pacing between fields and pages.

![Application workspace with the resume diff](docs/images/application-diff.png)

## Architecture

![Architecture: the browser clients, the API and worker with their tools, Postgres, and the outside services; forms stop before Submit until a person approves](docs/images/architecture.svg)

- **Backend:** Python 3.13, FastAPI with Pydantic, SQLAlchemy 2 (async) and Alembic, structlog and
  OpenTelemetry. Code under [`backend/src/teky`](backend/src/teky).
- **Worker:** arq on Redis runs the cron schedule (ingest, board polling, feeds,
  notifications) and one-off jobs (score, tailor, prepare, submit).
- **Browser:** Playwright drives Chromium, with adapters for Greenhouse, Lever, Ashby, Workday,
  Eightfold, IBM, iCIMS and Oracle and a generic form reader for everything else.
- **LLM:** all model calls go through one interface in
  [`backend/src/teky/llm`](backend/src/teky/llm), with a fake for tests and a demo mode. Text
  from postings, emails and pages is marked as untrusted before it reaches a prompt.
- **Dashboard:** Next.js, React and TypeScript, with API types generated from the committed
  OpenAPI snapshot.

Applications move through an explicit state machine; any transition it doesn't list raises an
error. The one exception is a practice run, which is withdrawn directly when a real application
replaces it. The diagrams, modules and safety controls are in
[docs/architecture.md](docs/architecture.md).

### Database

Postgres 17 with 18 tables (jobs, companies, applications, prepared forms, review items, ATS
accounts and more) in
[`backend/src/teky/db/models.py`](backend/src/teky/db/models.py), and 35 Alembic migrations in
[`backend/migrations/versions`](backend/migrations/versions). Tests check that the models match
the migrations and that a downgrade and upgrade round-trip cleanly.

### API

The FastAPI app serves 96 operations over 85 paths. Its OpenAPI schema is committed as
[`web/openapi.json`](web/openapi.json); [`scripts/check-openapi.sh`](scripts/check-openapi.sh)
fails CI when it drifts, and the dashboard's typed client is generated from it. Hosted, the API sits
behind Cloudflare Access and refuses requests that lack a valid Access signature.

### Extension

The copilot is a Manifest V3 Chrome extension in TypeScript, published on the Chrome Web Store. It
pairs with a Teky instance, runs only when clicked, only on the page already open, and never
presses Submit, Next or Send. Source in [`extension/`](extension).

## Dev and live

Teky runs as two hosted copies on one server with
[`compose.prod.yaml`](compose.prod.yaml), behind a Cloudflare Tunnel so nothing listens on a public
port. The dry-run setting is on in both, so an application is only submitted when the person
approves it with "submit for real".

![Release flow: a commit lands through the merge queue, CI runs on two self-hosted runners, main fast-forwards, the dev copy deploys and soaks, and promote-live.sh moves the live copy](docs/images/release-flow.svg)

- **Dev** follows `main` and updates itself within minutes of every push.
- **Live** follows a `live` branch that only moves through
  [`scripts/promote-live.sh`](scripts/promote-live.sh), run by
  [`scripts/soak-check.py`](scripts/soak-check.py) on a timer. Until the second user has onboarded,
  every commit that comes up healthy on dev is promoted, risky ones included. After that, a commit
  is promoted once it has soaked on dev with no new API or worker errors, no unhealthy containers
  and no failed rechecks, and risky changes (migrations, submit behaviour, blocked hosts, answer
  honesty, auth) wait for a person to promote them by hand.

Server setup, updates and backups are in [deploy/README.md](deploy/README.md).

## CI and the merge queue

Since 2026-11-19 every change lands through [`scripts/land.sh`](scripts/land.sh), so `main` only
moves to commits that passed CI; before that, commits were pushed directly. `land.sh` is a merge
queue: it
takes a push lock, rebases the branch on `origin/main`, runs CI on that exact sha, and only then
fast-forwards `main`. A failed run leaves `main` untouched. A failure that passes on its one
automatic rerun is recorded as a flake; while `main` is red, only a fix may land.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs on two self-hosted runners, a Mac
mini and a gaming PC ([`scripts/pc-runner/`](scripts/pc-runner)), with the checks split into two
shards so both work at once. A push runs only the jobs its changed files call for; a nightly run
does everything, dependency audits (pip-audit and pnpm audit) included. A CodeQL workflow is set up
to be run once the repo is public. Dependabot's PRs are rebased, re-authored and landed through
the same queue by [`scripts/land-dependabot.sh`](scripts/land-dependabot.sh) rather than GitHub's
Merge button. Its config is in [`docs/dependabot.yml`](docs/dependabot.yml): this copy keeps it out of `.github/`
so Dependabot doesn't run here.

**About this copy.** This repository is a filtered, read-only copy of my private working
repository. GitHub Actions is turned off here, so the CI, runners and CodeQL described above, and
the counts in [docs/numbers.md](docs/numbers.md), belong to the private original and don't run on
this copy. The main CI workflow and the runner setup target self-hosted runners; don't turn them
on in a fork as they are.

Backend checks are ruff, mypy `--strict` and about 3,600 pytest test functions (about 7,100
test cases with parameters); the web and extension have ESLint, TypeScript, Vitest and Playwright
end-to-end tests.

## How it was built

I designed the system and directed AI coding agents (Claude Code and Codex) to build it, through a
pipeline I set up around them. Since 2026-11-19 every change is written test-first, reviewed
according to its risk and landed through the merge queue above, so `main` only moves to commits
that passed CI.

Most fixes now come from the **lane loop**: a scheduler that picks the next piece of work from real
metrics (where practice runs stop on real forms, how well the scorer agrees with my own ratings,
which job sources lose jobs on the way to a good fit), runs one fix cycle per lane in a fresh git
worktree, and rechecks the result on the real forms after it deploys. Decisions about honesty,
account creation, migrations and anything that reaches the second user come back to me. How it
works: [docs/lane-loop.md](docs/lane-loop.md). The agent workflow itself is in
[agents/](agents).

**About the practice harness.** To find where form filling breaks, practice runs fill real
employers' application forms up to the Submit button with dry run forced on in the script
([`scripts/practice.sh`](scripts/practice.sh)), then stop. They never submit. The stops they hit
become the lane loop's backlog.

[![Teky in numbers](docs/images/numbers-headline.svg)](docs/numbers.md)

Counts and charts from the private original's merge queue, CI and lane loop are in
[docs/numbers.md](docs/numbers.md).

## License

[PolyForm Noncommercial 1.0.0](LICENSE): you may use, study and change Teky for any noncommercial
purpose. Required Notice: Copyright (c) 2026 Maddox Johnson.

Third-party files (the Jake's Resume template and the captured web pages the tests replay) keep
their own licences and owners: see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
