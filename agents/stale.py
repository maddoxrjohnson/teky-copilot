"""Which backlog clusters may already be fixed at HEAD.

A cluster is stale when every one of its apps was last filled (newest trace) before the
newest commit on origin/main that touched the fill code (the harness runs main). Its stop may be gone; recheck one app before
spending a diagnosis on it.
Usage: python3 .claude/workflows/stale.py [backlog dir, default var/practice]
Prints JSON {cluster key: {"stale": bool, "newest_fill": iso or null}}.
"""

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime

FILL_CODE = ["backend/src/teky/apply", "backend/src/teky/services/applying"]

last_change = int(
    subprocess.run(
        ["git", "log", "-1", "--format=%ct", "origin/main", "--", *FILL_CODE],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    or 0
)
def trace_time(path):
    # Traces are harness paths, so the time comes from the name (trace-prepare-20261121T063854...Z).
    m = re.search(r"(\d{8}T\d{6})\d*Z", os.path.basename(path))
    if m:
        return datetime.strptime(m.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=UTC).timestamp()
    return os.path.getmtime(path) if os.path.exists(path) else None


backlog = json.load(open(f"{sys.argv[1] if len(sys.argv) > 1 else 'var/practice'}/backlog.json"))
out = {}
for c in backlog:
    times = [t for t in map(trace_time, c.get("traces", [])) if t is not None]
    newest = max(times, default=None)
    out[c["key"]] = {
        # No trace at all: the app never reached a browser (or its trace is gone); treat as stale.
        "stale": newest is None or newest < last_change,
        "newest_fill": datetime.fromtimestamp(newest, UTC).isoformat(timespec="minutes") if newest else None,
    }
print(json.dumps(out))
