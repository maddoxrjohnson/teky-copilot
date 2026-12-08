#!/usr/bin/env -S python3 -I
"""Writes the lane loop's ledger: one line per cycle in .notes/lanes/<lane>.jsonl (the schema is
in scripts/lane-next.py, which reads it). Stdlib only. A cycle ends here: either it starts its land,
or it records why it didn't.

usage: scripts/lane-ledger.py [--lanes DIR] append LANE JSON
       scripts/lane-ledger.py [--lanes DIR] land LANE WORKTREE LOG JSON [--fix WHY]
       scripts/lane-ledger.py [--lanes DIR] tick LANE ITEM

  append   adds the cycle's line (JSON: an object with at least "action"); ts is stamped here
  land     starts WORKTREE's scripts/land.sh [--fix WHY] detached, output to LOG, then adds the
           line with land "started" and its land_pid; prints the pid. WORKTREE must be on
           lane/LANE. A land that dies within a few seconds gets land null, land_exit and exit 1.
  tick     marks the queue item "- ITEM" in DIR/LANE-queue.md done ("- [x] ITEM"); ITEM may be
           just its opening words when no other open item starts with them

A fix-main line needs main_run_id, or lane-next takes its landed fix for a failed one.
"""

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ACTIONS = (
    "fix-main", "fix-failure", "reland", "recheck", "flake", "pause", "resume", "new", "dependabot",
    "ask", "close-pr",
)  # fmt: skip
KEYS = {
    "ts", "action", "item", "land", "land_pid", "main_run_id", "recheck_ids", "metric_before",
    "metric_after", "tokens", "agents", "sha", "tier", "outcome", "why", "land_log", "land_exit",
    "pick", "targets", "persona",
}  # fmt: skip
# Seconds a just-started land.sh gets to fail on its own checks (dirty tree, not on a branch).
GRACE_S = float(os.environ.get("TEKY_LANE_GRACE_S") or 3)
# The same item pattern as lane-next.py's queue_items.
APP_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ITEM = re.compile(r"(\s*[-*]\s+)(?:\[( |x|X)\]\s*)?(.+)")


class Refused(Exception):
    pass


def check_lane(lane: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", lane):
        raise Refused(f"not a lane name: {lane!r}")


def entry_of(lane: str, text: str) -> dict[str, Any]:
    check_lane(lane)
    try:
        entry = json.loads(text)
    except ValueError as e:
        raise Refused(f"not JSON: {e}") from None
    if not isinstance(entry, dict):
        raise Refused("the line must be a JSON object")
    if entry.get("action") not in ACTIONS:
        raise Refused(f"action must be one of {', '.join(ACTIONS)}")
    unknown = sorted(set(entry) - KEYS)
    if unknown:
        raise Refused(f"unknown keys: {', '.join(unknown)}")
    if entry["action"] == "fix-main" and entry.get("main_run_id") in (None, ""):
        raise Refused("a fix-main line needs main_run_id (the inputs' run_id)")
    # Maddox's harness is the default and never written.
    if "persona" in entry and entry["persona"] != "quinn":
        raise Refused('persona must be "quinn" (leave it out for Maddox)')
    ids = entry.get("recheck_ids")
    if ids is not None and not (
        isinstance(ids, list) and all(isinstance(i, str) and APP_ID.fullmatch(i) for i in ids)
    ):
        raise Refused("recheck_ids must be a list of application ids (UUIDs)")
    return entry


def append(lanes: Path, lane: str, entry: dict[str, Any]) -> None:
    entry = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), **entry}
    lanes.mkdir(parents=True, exist_ok=True)
    with (lanes / f"{lane}.jsonl").open("a") as f:
        f.write(json.dumps(entry) + "\n")


def branch_of(worktree: Path) -> str:
    r = subprocess.run(
        ["git", "-C", str(worktree), "symbolic-ref", "--short", "-q", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip()


def land(
    lanes: Path, lane: str, worktree: Path, log: Path, entry: dict[str, Any], *, fix: str | None
) -> int:
    if entry.get("land") is not None or "land_pid" in entry:
        raise Refused("land and land_pid are set here, not by the caller")
    script = worktree / "scripts" / "land.sh"
    if not script.is_file():
        raise Refused(f"no scripts/land.sh in {worktree}")
    if (branch := branch_of(worktree)) != f"lane/{lane}":
        raise Refused(f"{worktree} is on {branch or 'no branch'}, not lane/{lane}")
    cmd = [str(script), *(["--fix", fix] if fix else [])]
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        out = log.open("ab")
    except OSError as e:
        raise Refused(f"can't write {log}: {e}") from None
    with out:
        # Its own session, so the land outlives the agent's shell and the workflow.
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=worktree,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                start_new_session=True,
            )
        except OSError as e:
            raise Refused(f"couldn't start {script}: {e}") from None
    entry = {**entry, "land_log": str(log)}
    deadline = time.monotonic() + GRACE_S
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.1)
    if proc.returncode not in (None, 0):
        try:
            append(lanes, lane, {**entry, "land": None, "land_exit": proc.returncode})
        except OSError as e:
            raise Refused(f"land.sh exited {proc.returncode}; no line written: {e}") from None
        tail = log.read_text(errors="replace").splitlines()[-5:]
        print(f"lane-ledger: land.sh exited {proc.returncode}: {' / '.join(tail)}", file=sys.stderr)
        return 1
    try:
        append(lanes, lane, {**entry, "land": "started", "land_pid": proc.pid})
    except OSError as e:
        # A land with no line is one lane-next can't see: stop it rather than leave it running.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        raise Refused(f"couldn't write the ledger line, land stopped: {e}") from None
    print(proc.pid)
    return 0


def tick(lanes: Path, lane: str, item: str) -> None:
    check_lane(lane)
    path = lanes / f"{lane}-queue.md"
    try:
        lines = path.read_text().splitlines(keepends=True)
    except OSError as e:
        raise Refused(f"can't read {path}: {e}") from None
    want = item.strip()
    open_items = []
    for i, raw in enumerate(lines):
        m = ITEM.match(raw.rstrip("\n"))
        if m and m.group(2) not in ("x", "X"):
            open_items.append((i, m))
    # A land may name an item by its title alone; the queue line goes on to explain it.
    found = [(i, m) for i, m in open_items if m.group(3).strip() == want]
    if not found:
        found = [(i, m) for i, m in open_items if m.group(3).strip().startswith(want)]
    if len(found) > 1:
        raise Refused(f"{len(found)} open items start with {item!r} in {path}; give more of it")
    if not found:
        raise Refused(f"no open item {item!r} in {path}")
    i, m = found[0]
    end = "\n" if lines[i].endswith("\n") else ""
    lines[i] = f"{m.group(1)}[x] {m.group(3).strip()}{end}"
    path.write_text("".join(lines))


USAGE = __doc__.split("\n\n")[1]


def main(argv: list[str]) -> int:
    lanes = HERE.parent / ".notes" / "lanes"
    if argv[:1] == ["--lanes"] and len(argv) > 1:
        lanes, argv = Path(argv[1]), argv[2:]
    fix = None
    if len(argv) >= 2 and argv[-2] == "--fix":
        fix, argv = argv[-1], argv[:-2]
        if not fix:
            print(USAGE, file=sys.stderr)
            return 2
    try:
        match argv:
            case ["append", lane, text] if fix is None:
                try:
                    append(lanes, lane, entry_of(lane, text))
                except OSError as e:
                    raise Refused(f"couldn't write the ledger line: {e}") from None
                return 0
            case ["land", lane, worktree, log, text]:
                return land(lanes, lane, Path(worktree), Path(log), entry_of(lane, text), fix=fix)
            case ["tick", lane, item] if fix is None:
                tick(lanes, lane, item)
                return 0
    except Refused as e:
        print(f"lane-ledger: {e}", file=sys.stderr)
        return 2
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
