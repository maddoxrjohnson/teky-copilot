# Agent workflow files

These are the files that drove the [lane loop](../docs/lane-loop.md), copied here so the agent
side of the project can be read alongside the code it produced.

| File | What it is |
| --- | --- |
| [lanes-skill.md](lanes-skill.md) | The runbook the orchestrating session followed each tick: route with `scripts/lane-next.py`, start a cycle, read its result, run its land, write decisions. |
| [lane-cycle.js](lane-cycle.js) | One cycle for one lane: prepare the worktree, pick, diagnose, fix test-first, review by tier, commit, return the land command; or a reland, recheck or Dependabot land. |
| [pick_filter.py](pick_filter.py) | Drops backlog clusters lane `access` must not pick (parked, awaiting a decision, recently tried). |
| [near_review.py](near_review.py) | Ranks clusters by how many applications they alone keep from reaching Review. |
| [stale.py](stale.py) | Flags clusters that may already be fixed on `main`, so they get a recheck before a diagnosis. |

They ran under Claude Code: the skill as a Claude Code skill, and `lane-cycle.js` under Claude
Code's workflow runner, which supplies `agent`, `budget`, `args` and the other globals the script
uses. They won't run on their own outside it.

The copies are whole and sanitized: the local checkout path is written `<repo>`, hosts are
`teky.example.com` and `server.example.com`, and the second user is called Quinn, as in the rest
of the repo. The private notes they read and write (`.notes/`: lane ledgers, queues, decisions,
parked items, guidance; `.plans/`) are gitignored and not included. The scripts they call
(`scripts/lane-next.py`, `scripts/lane-ledger.py`, `scripts/review-tier.py`, `scripts/land.sh`,
`scripts/practice.sh`) are in this repo.
