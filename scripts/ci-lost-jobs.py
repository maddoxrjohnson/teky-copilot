"""Says whether a red CI run failed only because a runner went away (the gaming PC slept, was
switched off mid-job, or crashed), so scripts/land.sh and ci-retry.yml can rerun it rather than
count it as a test failure. Stdlib only, like land-ledger.py.

  ci-lost-jobs.py RUN_ID        reads the jobs of the run's latest attempt with gh
  ci-lost-jobs.py --json FILE   reads them from a file of the same JSON instead

Prints "<job id> <runner name>" for each red job none of whose steps failed. Exits 0 when the
run has red jobs and every one was lost that way, 1 when any red job failed a step, timed out,
or none is red, and 2 when the jobs can't be read.
"""

import json
import subprocess
import sys
from typing import Any

RED = ("failure", "cancelled", "timed_out")


def lost(job: dict[str, Any]) -> bool:
    # A timeout is the job's own doing; a lost runner leaves its steps in_progress or cancelled.
    if job.get("conclusion") == "timed_out":
        return False
    return not any(step.get("conclusion") == "failure" for step in job.get("steps") or [])


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "--json":
        try:
            with open(argv[1]) as f:
                raw = f.read()
        except OSError as e:
            print(f"ci-lost-jobs: {e}", file=sys.stderr)
            return 2
    elif len(argv) == 1 and argv[0].isdigit():
        try:
            r = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{{owner}}/{{repo}}/actions/runs/{argv[0]}/jobs?filter=latest&per_page=100",
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=60,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"ci-lost-jobs: gh failed: {e}", file=sys.stderr)
            return 2
        if r.returncode != 0:
            print(f"ci-lost-jobs: gh failed: {r.stderr.strip()}", file=sys.stderr)
            return 2
        raw = r.stdout
    else:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        jobs = json.loads(raw)["jobs"]
        red = [job for job in jobs if job.get("conclusion") in RED]
        gone = [job for job in red if lost(job)]
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"ci-lost-jobs: can't read the jobs: {e!r}", file=sys.stderr)
        return 2
    for job in gone:
        print(job.get("id"), job.get("runner_name") or "unknown")
    return 0 if red and len(gone) == len(red) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
