# Teky

Teky runs the tedious half of a job search: it finds postings, tailors a resume to each one,
fills out applications, and drafts networking outreach — then waits for a human to approve
anything that leaves the machine.

> Work in progress. The pieces below land in phases; unchecked items aren't built yet.

## How it works

- [ ] **Discovery** — reads job-alert emails (LinkedIn, Handshake, Indeed, Hiring Cafe) from a
      Gmail label and resolves each listing to the company's own posting through public ATS
      APIs (Greenhouse, Lever, Ashby, Workday). Teky never logs into or scrapes job platforms.
- [ ] **Resume tailoring** — the master resume is YAML made of individual facts, rendered through
      a LaTeX template. An LLM selects and rephrases facts for each posting; a verifier rejects
      anything that isn't traceable back to the source. Compiled with Tectonic and trimmed until
      it fits on one page.
- [ ] **Applying** — Playwright fills ATS forms, captures a pre-submit snapshot, and stops for
      review. Anything uncertain (unknown questions, CAPTCHAs, login walls) is escalated.
- [ ] **Copilot extension** — for platform-only listings, a browser extension autofills the
      form you have open; you press submit.
- [ ] **Networking** — finds recruiters, hiring managers, engineers and alumni at a company from
      its own team pages, GitHub and (optionally) Brave Search, guesses addresses from the
      domain's pattern with a DNS MX check (and Hunter when configured; mail servers are never
      probed), and drafts emails and LinkedIn notes that only cite facts from the master resume.
      Approved emails go out as plain text from your Gmail at jittered times in working hours,
      under a daily cap, with one follow-up at most and none once someone replies. LinkedIn
      notes are only inserted by the extension; you press send.
- [ ] **Review dashboard** — one queue for everything waiting on a decision, plus an email
      digest.

## Stack

| | |
|-|-|
| API | FastAPI, SQLAlchemy 2 (async), Alembic, Pydantic |
| Workers | arq on Redis |
| Data | Postgres 17 + pgvector |
| Web | Next.js, React, TypeScript, Tailwind |
| LLM | Anthropic Claude |
| Infra | Docker Compose, GitHub Actions |

## Running locally

```sh
cp .env.example .env
cp resume/example.yaml resume/master.yaml   # then make it yours; it stays out of git
docker compose up --build
```

API on `localhost:8000` (docs at `/docs`), dashboard on `localhost:3000`. `resume/` is mounted
read-only into the API and worker, so edits to `master.yaml` need only a worker restart. The image
ships Tectonic with its TeX bundle already cached, so compiling resumes needs no network.

### Development

```sh
docker compose up -d postgres redis

scripts/install-tectonic.sh
cp resume/example.yaml resume/master.yaml   # then make it yours; it stays out of git
cp profile.example.yaml profile.yaml        # what application forms are filled from; also out of git

cd backend
uv sync
uv run playwright install chromium          # browser tests skip without it
uv run alembic upgrade head
uv run teky serve --reload
uv run arq teky.worker.main.WorkerSettings
uv run teky render-resume | tectonic -X compile -   # preview the full master resume
TEKY_TEST_DB=1 uv run pytest

cd ../web
pnpm install
pnpm dev
```

The Copilot extension lives in `extension/`. Build it with `pnpm install && pnpm build` there (or
`pnpm dev` to rebuild on save), then in Chrome open `chrome://extensions`, turn on Developer mode,
choose **Load unpacked** and pick `extension/dist`. Create a pairing token under Settings →
Copilot extension in the dashboard and paste it into the extension's Settings along with the API
URL (`http://localhost:8000` by default). The extension only runs when you click it, only talks
to that local API, and never presses submit, next or send for you. Approved copilot applications
wait at the top of the dashboard's Applications page.

Outreach email is sent through the Gmail account `uv run teky auth gmail` connects. It asks for
read and send access; if you connected before sending existed, or unticked send on Google's
consent screen, run it again (Settings shows whether sending is allowed). Contact discovery takes
three optional keys in `.env`: `TEKY_BRAVE_API_KEY` (web search), `TEKY_GITHUB_TOKEN` (higher
GitHub rate limit) and `TEKY_HUNTER_API_KEY` (address patterns and verification). Each one that's
missing just turns that source off; Settings shows which are set.

`pnpm e2e` in `extension/` loads the built extension into Chromium and fills synthetic board pages
served from localhost against a freshly seeded API (Postgres and Redis must be running).

## License

[PolyForm Noncommercial 1.0.0](LICENSE)
