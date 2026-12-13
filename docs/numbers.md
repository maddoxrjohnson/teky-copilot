# Teky in numbers

Generated on 2026-12-18 by `scripts/public_numbers.py` from the merge queue's
ledger, the lane loop's ledgers, git history and GitHub Actions. Counts only. The
charts come from the same run; the lists and tables under each are their exact values.

![Teky in numbers](images/numbers-headline.svg)

## History

![Commits on main per week](images/numbers-commits.svg)

- Commits on main: 807, from 2026-10-19 to 2026-12-18
- Commits per week: median 84, busiest week 186 (over 9 weeks)
- pytest test functions in `backend/tests`: 3,635

## Merge queue (`scripts/land.sh`)

![Merge-queue land attempts per week](images/numbers-queue.svg)

- Land attempts (ledger since 2026-11-21): 361 landed, 49 failed (88.0% landed); 359 distinct commits landed
- Main only moves to a sha whose CI passed, so a failed land leaves main untouched
- Flaky tests recorded (failed once, passed on the automatic rerun): 7
- Dependabot updates landed through the queue: 29

## CI (self-hosted runners)

![CI runs that ran checks, per week](images/numbers-ci.svg)

- `ci` runs that ran checks since 2026-10-20: 545, 87.0% passed
  - Merge-queue runs (`queue/*` branches, the run a land waits for): 410, 94.6% passed
  - Nightly and manual runs (every check): 36, 86.1% passed
  - Pushes to main that didn't come through the queue: 99, 53.3% passed
- Not counted: 379 pushes to main of a sha that had already passed on
  its queue branch, where `ci` skips every check
- Passed is the share of runs that finished with a pass or a fail (cancelled runs
  left out)

| Month | Runs | Passed | Median time, start to finish (waits included) |
| --- | ---: | ---: | ---: |
| 2026-10 | 95 | 51.2% | 8 min |
| 2026-11 | 296 | 94.6% | 11 min |
| 2026-12 | 154 | 92.7% | 29 min |

## Lane loop

![Lane-loop cycles by lane and outcome](images/numbers-lanes.svg)

| Lane | Land started | Rechecked | Nothing to fix | Needed a decision | Other |
| --- | ---: | ---: | ---: | ---: | ---: |
| access | 161 | 59 | 130 | 14 | 3 |
| sources | 35 | 1 | 26 | 6 | 1 |
| scoring | 36 | 3 | 22 | 8 | 5 |
| deps | 30 | 0 | 0 | 0 | 42 |

| Cycle outcome | Count |
| --- | ---: |
| land started | 262 |
| recheck nothing to run | 98 |
| nothing fixable | 80 |
| rechecked | 63 |
| other | 37 |
| review blocked | 14 |
| decision | 14 |
| skipped | 3 |
| no metric | 2 |
| legacy closed | 2 |
| pick failed | 2 |
| land refused | 1 |
| recheck failed | 1 |
| prepare refused | 1 |
| not on main | 1 |
| fix failed | 1 |

| Review tier (`scripts/review-tier.py`) | Count |
| --- | ---: |
| review | 217 |
| none | 8 |
| tests-only | 2 |

![Lane-loop agents and output tokens per week](images/numbers-agents.svg)

- Cycles: 582 (access 367, sources 69, scoring 74, deps 72)
- Agents run: 2785; output tokens: 20,038,764 (over the 516 cycles whose ledger line records them)
- Lane A rechecks on real forms after a land: 55, 42 targeted stops gone in all

![Scoring agreement with my own ratings](images/numbers-ratings.svg)

- Scoring metric (ratings-eval agreement with my own ratings): 0.798 -> 0.843 -> 0.914 across lane C's changes (recorded by hand, not computed)

## Week by week

Weeks start Monday. Blank: no ledger or history for that week yet.

| Week of | Commits on main | Lands landed | Lands failed | CI passed | CI failed | Lane-loop agents | Output tokens |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 2026-10-19 | 181 |  |  | 40 | 36 |  |  |
| 2026-10-26 | 32 |  |  | 4 | 6 |  |  |
| 2026-11-02 | 25 |  |  | 0 | 0 |  |  |
| 2026-11-09 | 108 |  |  | 0 | 0 |  |  |
| 2026-11-16 | 129 | 34 | 9 | 62 | 7 | 146 | 987,293 |
| 2026-11-23 | 186 | 193 | 14 | 203 | 9 | 1,727 | 13,261,664 |
| 2026-11-30 | 57 | 54 | 6 | 60 | 5 | 650 | 3,723,057 |
| 2026-12-07 | 84 | 75 | 18 | 83 | 6 | 262 | 2,066,750 |
| 2026-12-14 | 5 | 5 | 2 | 9 | 0 | 0 | 0 |
