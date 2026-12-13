# The lane loop

The lane loop is how most of Teky's fixes get made. It is a scheduler around AI coding agents:
each tick it reads real metrics, picks one piece of work for one lane, runs a fix cycle in fresh
agents inside that lane's own git worktree, lands the result through the merge queue, and later
checks on the real forms whether the fix worked. Work that needs a human call goes to a human
instead of being decided by an agent.

It ran under Claude Code: a skill drives the ticks ([agents/lanes-skill.md](../agents/lanes-skill.md))
and each cycle is a workflow script ([agents/lane-cycle.js](../agents/lane-cycle.js)). The parts
that decide and record things are plain, stdlib-only Python scripts in this repo.

## Lanes

Each lane has its own worktree (`.claude/worktrees/<lane>` on branch `lane/<lane>`), its own test
database and its own ledger, so lanes run in parallel, one cycle per lane at a time.

| Lane | Works on | Where its work comes from |
| --- | --- | --- |
| `access` | filling ATS forms | the practice harness's stop backlog |
| `sources` | finding and linking jobs | `teky sources-metric`: jobs lost on the way to a good fit on a fillable ATS |
| `scoring` | the fit score | `teky ratings-eval`: how well scores agree with hand ratings |
| `deps` | Dependabot PRs | open PRs, oldest first |

Hand-fed queue items go first in every lane; with none, a lane picks its own work from its metric.

## One cycle

![One lane-loop cycle: metric sources feed scripts/lane-next.py, the lane-cycle workflow prepares, picks, diagnoses, fixes test-first, reviews by tier and commits, then the change lands, deploys to the dev copy and is rechecked on the real forms; critical calls, blocked fixes and paused lanes go to a person](images/lane-loop.svg)

### Picking: `scripts/lane-next.py`

[`scripts/lane-next.py`](../scripts/lane-next.py) reads the land ledger (through
`scripts/land-status.sh --json`), every lane's ledger and its queue file, and prints one JSON
object: which lane, which action, why, and the inputs its agents need. The actions, roughly in
priority order:

- `fix-main` when `main` is red (nothing else starts), `fix-failure` when the lane's last land
  failed on its own change, `reland` when a land was interrupted or refused;
- `recheck` once a landed change is deployed, before the lane gets new work;
- `flake` for a test the land ledger calls flaky;
- `new` work, round-robin over the lanes that have some;
- `pause` after two failed fixes of one failure or two flat rechecks;
- `wait` and `idle` when nothing can run.

### The cycle: `lane-cycle.js`

[agents/lane-cycle.js](../agents/lane-cycle.js) runs one action for one lane in fresh agents.

- **Prepare.** The lane's worktree is cleaned and put on `origin/main` (or on its failed land, for
  a fix).
- **Pick (lane `access`).** The backlog is clusters of stops from practice runs: "this field on
  this ATS couldn't be filled". [`pick_filter.py`](../agents/pick_filter.py) drops what is parked,
  waiting on a decision or recently tried; [`near_review.py`](../agents/near_review.py) ranks
  clusters by how many applications they alone keep from reaching Review;
  [`stale.py`](../agents/stale.py) flags clusters that may already be fixed on `main`, which get a
  cheap recheck before any diagnosis. When fewer than three fixable clusters are left, a fresh
  practice run refills the backlog.
- **Diagnose.** A strong model reads the failing field in the real page, from the Playwright trace
  of that run. A diagnosis without a real trace is rejected; no fix is written from a guess.
- **Fix.** Test-first: the mock form reproduces the bug, the test fails, then the fix makes it
  pass. Only the new and nearby tests run locally; the full suite runs in CI. The model ladder is
  Sonnet, then Opus, then a deeper Opus agent if the first two fail.
- **Review.** [`scripts/review-tier.py`](../scripts/review-tier.py) decides from the diff alone, so
  an agent can't argue its change down a tier. Tests, fixtures, docs, selector or wait lines in one
  adapter's own module, or a new feed parser need no separate review. Anything else, and anything touching submit, blocked
  hosts, answer honesty, migrations, auth, ATS accounts, the second user's data or scoring, gets
  one review round and a re-review of the fix diff. If blocking findings remain, the patch is saved
  and the question goes to a human; there is no third round.
- **Land.** The cycle commits and returns a command; the orchestrator runs
  [`scripts/lane-ledger.py land`](../scripts/lane-ledger.py), which starts
  [`scripts/land.sh`](../scripts/land.sh) detached and records the land in the lane's ledger.

Hard limits per cycle: two items reach the fix ladder, five diagnoses, one review round plus the
fix re-review. Most ledger lines also record the agents and output tokens the cycle used.

### Rechecking

After a land is deployed to the dev copy, the next cycle for that lane is a recheck:

- `access` re-runs the practice harness on the same applications and counts how many of the stops
  the fix went after are gone. Withdrawn applications and closed postings don't count either way.
- `scoring` re-runs `ratings-eval` on the dev copy. A scoring change must also show, in its tests on
  a fake rated set, that it improves agreement overall and worsens it in no score band.
- `sources` re-reads `sources-metric` for that source a week after the land.

Two rechecks in a row with nothing gained pause the lane until a human looks at it.

## What goes to a human

Agents never decide these; the cycle returns them as decisions and the lane waits:

- fetching or automating a site in a new way, or anything near a service's terms;
- pacing, account creation, sign-in, CAPTCHA or submit behaviour;
- an answer that states a fact the profile doesn't support;
- migrations of the real database, deleting or bulk-changing real data;
- new LLM calls per job, a new paid service, or more cost;
- scoring behaviour, anything that reaches the second user, or the `live` branch;
- weakening a rule or a test;
- a fix still blocked after its re-review, a land failure nobody could fix, or a lane paused by
  `lane-next.py`.

Dependabot majors and Docker image bumps also wait for a human; grouped minor and patch updates
land by themselves.

## Safety rules every cycle carries

- Never fetch or automate LinkedIn, Indeed, Handshake or Hiring Cafe, never solve a CAPTCHA, keep
  the human pacing.
- Practice runs only through `scripts/practice.sh --remote`, which forces dry run: forms are filled
  up to Submit and never submitted.
- No real profile data in tests. Nothing reaches `main` except through the merge queue.

The numbers the loop produced are in [numbers.md](numbers.md).
