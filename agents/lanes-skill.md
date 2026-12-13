---
name: lanes
description: Runbook for Teky's lane loop ("run the lane loop", "continue the lanes", /loop on lanes). Each tick asks scripts/lane-next.py what runs next, runs one lane-cycle workflow in fresh agents (fix test-first in the lane's worktree, review by tier, start the land; or a reland or a harness recheck), and writes what goes to Maddox. Replaces the refine-applications loop. Use when Maddox asks to run, resume, pause or stop the lane loop, or for its digest.
---

# Lane loop

Spec: `.plans/hosted-only-and-parallel-lanes-spec.md` (Phase 0 steps 6-9, Phase 2 lanes). Plan:
a private plan (not included).

Lanes: `access` (A, forms: picks its own work from the harness backlog), `sources` (S) and
`scoring` (C) (queue items first, then a self-pick from maddox.teky.example.com's numbers), plus any lane with a
ledger file (`drill` for drills). Each lane works in `.claude/worktrees/<lane>` on `lane/<lane>`
with its own test DB; the cycle creates the worktree if it's missing.

Lane `deps` lands open Dependabot PRs (lane-next asks `gh pr list --author app/dependabot`), one
per cycle, oldest first, through `scripts/land-dependabot.sh --prepare-only` into
`.claude/worktrees/deps` and then the merge queue. Maddox's rule (11-23): it lands by itself only
grouped minor/patch PRs (branch not under `dependabot/docker/`, last segment `minor-and-patch-*`).
Every other PR (majors, any `dependabot/docker/...` such as a Python runtime bump) waits for his
OK: `- #N` in `deps-queue.md`. Items are `#N@<first 12 of the head oid>`, so a PR Dependabot pushes
again comes back as a new item. Deps never gets fix-main or fix-failure: a land that fails on its
change pauses it for him. Never press GitHub's Merge button.

Files, all in `.notes/lanes/` unless said:
- `<lane>.jsonl`: the ledger, one line per cycle (schema in `scripts/lane-next.py`). Written by
  `scripts/lane-ledger.py`: the cycle writes its own line, except a land: the cycle returns
  `land_cmd` and this skill runs it (`land` starts land.sh and records `land_pid`, plus
  `main_run_id` for fix-main); this skill also writes pause and resume lines.
- `<lane>-queue.md`: hand-fed items, `- text`; ticked (`- [x]`) by the cycle's `after_land` once its land starts.
  A lane A item is a cluster-key or label substring to try first (e.g. `- field of study`), or
  `- [direct] <text>` for a feature or follow-up no cluster matches: the cycle skips the backlog
  pick and works it like an S/C queue item.
  `deps-queue.md` is different: `- #N` approves Dependabot PR N; nothing ticks it.
- `log.md`: each cycle's summary, dated. `digest-<date>.md`: the daily digest.
- `.notes/refine/decisions.md` (Open/Answered), `.notes/refine/parked.md`, `.notes/refine/guidance.json`
  stay where the refine loop kept them.

The main session is only the orchestrator: it never reads traces, diffs or code during the loop.
An item he already approved (critical-list scope answered in decisions.md) runs with `approved: "<his answer, short>"` in the args, so the reviewer flags only what that answer doesn't cover (it re-flagged C2, C6 and the Workday pacing otherwise).

**Lanes run in parallel (his OK 11-23: the point of lanes).** Keep one cycle running per lane, up
to three at once (A, C or S, deps), never two in the same lane. When a cycle ends, route with
lane-next; if it names a lane whose cycle is still running, start the next lane's queue item by hand
(lane-next's format, `why: "parallel"`, plus `stale_done: true` for lane A queue items, which skips a
pointless stale recheck). Tests still take turns through `~/.cache/teky/test.lock` and practice runs
wait for CI, so WSL memory and the Mac stay safe. After a land, `ssh deploy@server.example.com 'sudo
systemctl start teky-update@teky-maddox.service'` deploys it at once instead of on the 5-min timer.
Loop mode is exempt from the global two-loops rules (cycles run in fresh agents and return short
summaries); if the context gets large, update HANDOFF and let compaction run.

## One tick

1. **Answers first.** If Maddox answered anything in `decisions.md` "Open" in chat: record it
   under "Answered", add a guidance entry (`{keys: [substrings], answer}`) when it says how to fix
   something, unpark what it frees, and resume a paused lane:
   `scripts/lane-ledger.py append <lane> '{"action": "resume", "why": "<his answer, short>"}'`.
2. **Route:** `scripts/lane-next.py` (it reads `land-status.sh --json` itself). Note `action`,
   `lane`, `why`. Tell him in one line what runs and why.
   Lane A alternates with Quinn's persona: on `access` `new` not `direct`, if the last `new` line in
   `.notes/lanes/access.jsonl` has no `persona`, run `scripts/hosted-stops.sh quinn` (agents can't:
   it ssh-es to the deploy server). Any non-zero exit or no cluster of kind mechanical, link_miss or
   answerable: keep the plain pick, `quinn_stops: null`. Else rerun `scripts/lane-next.py --persona quinn`
   and use its output plus `quinn_stops` (the parsed JSON) as the cycle's args. A Quinn cycle with
   nothing fixable falls back to Maddox's pick by itself.
3. **By action:**
   - `idle`: nothing to do. ScheduleWakeup 1800 s. After 3 idle ticks in a row with no queue items
     and no answer pending, stop the loop (see "Stopping").
   - `wait`: a land is in flight. ScheduleWakeup 900 s (a land takes 15-30 min; the land-status
     hooks also tell you when it ends).
   - `pause`: two failed fixes of one failure, an abandoned failure, or a flat metric. Write a
     decision (below) with the `why` and the inputs' `failure`, then
     `scripts/lane-ledger.py append <lane> '{"action": "pause", "item": <failure or null>, "why": "<why>"}'`.
     A paused lane gets nothing until a resume line; other lanes go on.
   - `ask` (deps): Dependabot PRs that need his OK, all in `inputs.prs`. Add ONE entry to
     `decisions.md` "Open" listing each PR (number, title, url, what it bumps) with a
     recommendation per PR (land / wait / close, and why: release notes, breaking changes, CI
     impact), tell him in chat, then one line per PR:
     `scripts/lane-ledger.py append deps '{"action": "ask", "item": "#N@<oid12>"}'` (the PR's
     `item`), so it isn't asked again. His "land #N" → add `- #N` to `deps-queue.md` and record
     the answer; his "close #N" → `gh pr close N --comment "<his reason>"`.
   - `close-pr` (deps): a deps land finished with no failure. Confirm it landed: in
     `~/.cache/teky/land/lane-deps.json` (branch `lane/deps`) `state` is `landed`; take its
     `sha`, `git fetch -q origin` and `git merge-base --is-ancestor <sha> origin/main`. If both
     hold: `gh pr close N --comment "Landed on main as <short sha> through the merge queue." --delete-branch`,
     then `scripts/lane-ledger.py append deps '{"action": "close-pr", "item": "<item>", "sha": "<sha>"}'`.
     If not, don't close: append the close-pr line with `"outcome": "not_on_main"` and
     `"why"`, and tell him. If `gh pr close` fails, append the close-pr line with
     `"outcome": "close_failed"` and the error as `"why"`, and tell him to close it by hand (so it
     isn't retried every tick).
   - anything else (`new`, `fix-failure`, `fix-main`, `reland`, `flake`, `recheck`, `dependabot`): one
     `Workflow {scriptPath: "<repo>/.claude/workflows/lane-cycle.js", args}` (always the
     scriptPath: `name: "lane-cycle"` runs the copy registered at session start, so edits made
     during the session don't take effect, 12-01) with args = lane-next's
     whole output plus `date` (UTC `YYYY-MM-DD`) and, for lane A, optional `focus` / `exclude`
     (key substrings). The cycle's agents read guidance.json themselves. Wait for its notification.
4. **Read the result** (`summary` ≤15 lines; `outcome`, `sha`, `land_cmd`, `after_land`,
   `needs_decision`, `parked`, `problems`, `tokens`, `agents`):
   - `land_ready`: the cycle committed and stops short of the land (an agent there misreported
     exits and skipped ticks, 11-27/28). From `<repo>`, run `land_cmd` exactly as given
     (one Bash call; it returns at once). Exit 0 with a bare pid on stdout: the land started; run
     each `after_land` command in order (queue tick; for direct items, the
     `recheck_nothing_to_run` line), then treat it as `land_started` below. Exit 2 (nothing
     written): `scripts/lane-ledger.py append <lane> '<refused_line + "why": stderr>'`, then as
     `land_refused`. Exit 1 (land.sh died at once; lane-ledger wrote land null): as
     `land_refused`. Never run `scripts/land.sh` yourself.
   - Append `## <date> <lane> <action>` + the summary (and the land's pid/exit) to `log.md`.
   - Each `needs_decision` → a decision (below). Each `parked` → a dated line in `parked.md` holding its `key` verbatim in backticks (from the result's `parked[].key`, not the summary's shortened one): `.claude/workflows/pick_filter.py` drops every cluster whose key starts with it, or whose label equals its label part (`adapter | reason | label`; labels of 12+ characters), so a paraphrase parks nothing. Keep the label part whole and never cut a key down to an `adapter | reason` prefix when it has a label: the reason is model-written and reworded every run (12-04), the label is the page's text.
   - `land_started`: tell him the sha and the log; HANDOFF says "landing <sha> (log)".
   - `nothing_fixable` twice in a row for one lane (lane A stays in rotation whatever it finds, and
     each such cycle may spend a fresh harness run): pause it (step 3's pause line, why "nothing
     fixable twice") and tell him what the backlog holds.
   - deps `prepare_refused`, `conflict` or `already_on_main`: log it and go on; the problem line
     says why. `prepare_retry` (gh or fetch trouble, nothing recorded): the next tick tries the
     same PR; twice in a row → as `land_refused` below. `worktree_problem`: the cycle wrote a
     pause line for deps and returns a `needs_decision`; write that decision as usual.
     `prepare_unknown`: as below.
   - `land_unknown`, `land_refused`, `not_ready`, `bad_args`, `recheck_failed`, or a problem
     "ledger line not written": look at the log/ledger yourself (a few commands), fix the cause
     or write the missing line with `lane-ledger.py append`, before the next tick. Twice in a row
     for the same lane → stop and tell him.
   - S/C self-pick outcomes (lane-next backs the lane off 12 h on each): `needs_ratings` (C has
     under 50 ratings: pass on the summary's "tell Maddox" line, how many more he needs),
     `nothing_fixable` (every candidate picked before or none losing anything), `decision` (the
     pick needed his call: write it as usual). `pick_failed`: the read-only report didn't run;
     as `recheck_failed`.
   - `needs_reports` (C/S self-pick or recheck; no agent ran, nothing written): workflow agents may
     not ssh to maddox (the permission checker denies them, 11-29), so the main session runs each
     command in `report_cmds` (key -> read-only shell command) itself, one Bash call per command,
     and reruns the same cycle with `reports: {<key>: <stdout verbatim>, ...}` in its args
     (`deployed` and `sources_metric_since` are objects: `deployed: {<sha>: true|false}`,
     `sources_metric_since: {<iso>: <stdout>}`; `ran_at_utc`, `maddox_head` as given). If `ratings-eval --examples 10` is refused (unrecognized argument), pass
     `ratings_eval_examples: null` plus `ratings_eval`. Never pass
     output from an earlier tick; a failed command → that key stays out and the cycle asks again
     (twice → as `land_refused`). For his 11-29 answer ("main session runs the reports").
   - `not_deployed` (C recheck: the landed sha isn't on maddox yet) and `too_early` (S recheck
     before `not_before`): no line written; lane-next offers the recheck again.
   - `still_running` (pick's fresh or stale harness run), or `recheck_failed` with "still running:
     <log>": a detached practice run is still going. Wait for `<log>.exit` (one background
     until-loop), then rerun the same cycle with the same args; it picks the result up. For a stale recheck
     (problem "stale recheck: still running: <log>") add `stale_done: "<log>"` to the rerun's args:
     the re-pick finds other stale clusters every time, so the rerun diagnoses without another recheck.
   - A problem naming `lane/<lane>-held`: fix-main moved that lane's unlanded commits aside. Put
     it in HANDOFF; once main is green, land them (rebase the held branch on origin/main into the
     lane worktree, then a `reland`).
5. **Next tick:** after `land_started`, ScheduleWakeup 900 s; after any other cycle, 60 s.

## Decisions (what goes to him)

Add it to `decisions.md` "Open" (question, options, recommendation first) and to HANDOFF "Ask the
user first", then one PushNotification per tick that added any (load it with
`ToolSearch select:PushNotification`). Never decide these alone (the cycle returns them as
`needs_decision`):
- fetching or automating any site or API in a new way, or anything near a service's terms
- pacing, account creation, sign-in, CAPTCHA or submit behaviour
- an answer that states a fact about Maddox the profile doesn't support (honesty)
- `teky_real` migrations, deleting or bulk-changing real data
- new LLM calls per job, a new paid service, or more cost
- product behaviour beyond filling: scoring, anything that reaches Quinn, the `live` branch
- weakening a rule in CLAUDE.md, or a test
- a fix still blocked after the re-review (a third round needs his OK)
- an abandoned land failure (only he dismisses it), or a lane paused by lane-next

## What a cycle does (`.claude/workflows/lane-cycle.js`)

Prepare the worktree (clean; new/flake on origin/main with nothing unlanded; fix-failure and
reland on the branch as it is; fix-main from origin/main, unlanded commits moved to
`lane/<lane>-held`). Lane A new work: pick from the harness backlog (`var/practice/backlog.json`,
fresh `practice.sh --remote run --n 8` when fewer than 3 fixable clusters are left), rank with
`near_review.py` / `stale.py`, recheck up to 3 stale picks on the harness. Diagnose (deep, Opus
medium) from real trace DOM copied to `var/artifacts/harness/<id>/`. Fix test-first, targeted
tests only (Sonnet high → Opus medium → deep). `scripts/review-tier.py` on the staged diff decides
the review: `review` → reviewer (Opus), fixes, re-review of the fix diff at medium; blocking left →
patch saved to `var/lanes/patches/`, decision, no land. Commit as Maddox; the main session then
runs the returned `land_cmd` (`scripts/lane-ledger.py land` starts `land.sh` from the worktree). A recheck runs
`practice.sh --remote run --n 0 --recheck …` for the landed apps.

Lane A recheck ids drop apps that can't show the fix worked: withdrawn, posting closed, another
adapter than the cluster's, or another ATS than the app the diagnosis read (harness DB, read-only).

S/C self-pick (`inputs.pick`, spec "Self-pick for S and C"): C runs `teky ratings-eval --examples 10`
on maddox (read-only) and picks the band or reason theme with the most disagreement; under 50
ratings → `needs_ratings`. S runs `sources-report` and `sources-metric` on maddox (user pool) and
`sources-metric` on the harness (quinn pool) and picks the source+pool losing the most jobs on the
way to a good fit on a fillable ATS (linking, polling or queries). Both skip `picked_before`, mark
every line `pick: true`, keep the review tier and decision list, and put `targets` on the landed
line: `{metric: "ratings-eval", before, sha}` or `{metric: "sources-report", before, source, pool,
not_before (commit + 7 days), sha}`. A C fix must show ratings-eval before/after on fake data and
ship only if it improves overall and worsens no band.

`dependabot` (lane deps) skips all of that: `land-dependabot.sh --prepare-only` resets
`.claude/worktrees/deps` to the PR rebased on origin/main and re-authored as Maddox, then
`lane-ledger.py land` starts the land. Refused (exit 2) or a rebase conflict (exit 1: Dependabot
rebases it, and the new push is a new item) records `prepare_refused` / `conflict` and lands
nothing; a PR already on main is closed (`already_on_main`).

Hard limits in the script: 2 items reach the fix ladder, 5 diagnoses, 1 review round + fix
re-review. Output tokens and agent counts go into each ledger line; a token cap is set after a week
of data.

**Metric.** Lane A: of the stops the landed new work went after (lane-next's `targets`), how many
are gone from their apps after the recheck: the line gets `metric_before: 0`,
`metric_after: <gone>`, so two rechecks in a row with nothing gone pause the lane. Withdrawn apps
and closed postings in the recheck count on neither side (listed as uninformative); none left →
no metric. S and C (recheck with `targets[].metric`): C checks the landed sha is deployed on maddox,
then reruns ratings-eval (`metric_before`/`metric_after` the metric line); S reruns sources-metric
`--since not_before - 7 days` for that source and pool (per-week fillable_ats, raw counts in `why`).
It reads every due target; the line's `targets` lists the ones it read (with `after`), which marks
them done. Several → `metric_before`/`metric_after` are sums over the targets of one metric. A
target not deployed or not yet due stays off the line for a later tick; none read → no line.

## Daily digest

`teky-lane-digest.timer` (WSL user timer, 08:10 ET) runs `scripts/lane-digest.py --write --email`: yesterday's ledger lines (all lanes), `~/.cache/teky/land/events` and `flakes`, land status, the soak verdict and auto-promotes (`scripts/soak-check.py`, its own hourly timer), parked items, open decisions; written to `digest-<date>.md` and emailed. If the first tick of a new UTC day finds `digest-<yesterday>.md` missing, run `scripts/lane-digest.py --lanes <repo>/.notes/lanes --write` (no `--email`: the timer already mails, and a second run sent him two emails 11-24), then a PushNotification headline: "Lanes <date>: N landed, M failed, K parked, T tokens".

## Stopping

Stop when he says stop, after 3 idle ticks with nothing queued or pending, when everything left
waits on him, or after two broken ticks in a row (step 4). On stopping: no new ScheduleWakeup
(`ScheduleWakeup stop: true` in /loop), update HANDOFF (lanes' state, landing shas, open
decisions, parked), PushNotification, and tell him what waits on him.

## Account safety (the cycle's briefs carry this; never loosen it)

- Never fetch or automate LinkedIn, Indeed, Handshake or Hiring Cafe; never solve a CAPTCHA; keep
  the human pacing. Practice runs only through `scripts/practice.sh --remote` (dry run forced,
  limits enforced). Never approve or submit.
- No real profile data in tests. Agent files never go into git. No plain `git push`: lands go
  through `lane-ledger.py land` → `land.sh`. The loop never starts, stops or restarts Teky's local
  services.
