"""The land ledger: what scripts/land.sh is doing or last did for each branch, so a land that
ran detached can be read back without its log. Stdlib only, since neither WSL nor the CI VM
has jq. Run from the checkout being landed:

  start KEY=VALUE...    a fresh entry in state running (prints a note if it retries a failure)
  refresh               the sha, commits and files again, after the rebase
  set KEY=VALUE...      fields; failed_tests takes one id per line, rerun takes true/false,
                        pid and lost_reruns a number
  state STATE [REASON]  a state change, appended to the events file too
  parse                 failing test ids in a `gh run view --log-failed` on stdin
  attribute [MAIN_LOG]  labels each failing test, given main's failed log if main is red
  flakes                appends the first attempt's failing tests to the flakes file
  dismiss               drops the branch's entry (refused while its land runs), with an event

The ledger directory and branch come from LAND_DIR and LAND_BRANCH.
"""

import fcntl
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("LAND_DIR", ""))
BRANCH = os.environ.get("LAND_BRANCH", "")
ENTRY = ROOT / (re.sub(r"[^A-Za-z0-9._-]", "-", BRANCH) + ".json")
SHORT = 12


def now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout


def load() -> dict[str, Any]:
    try:
        entry: dict[str, Any] = json.loads(ENTRY.read_text())
    except (OSError, ValueError):
        return {}
    return entry


def save(entry: dict[str, Any]) -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    tmp = ENTRY.with_name(f".{ENTRY.name}.{os.getpid()}")
    tmp.write_text(json.dumps(entry, indent=2) + "\n")
    tmp.replace(ENTRY)


def from_git(entry: dict[str, Any]) -> None:
    entry["sha"] = git("rev-parse", "HEAD").strip()
    log = git("log", "--reverse", "--format=%H%x09%s", "origin/main..HEAD")
    entry["commits"] = [
        {"sha": sha, "subject": subject}
        for sha, _, subject in (line.partition("\t") for line in log.splitlines())
    ]
    entry["files"] = git("diff", "--name-only", "origin/main...HEAD").split()


def event(state: str, sha: str) -> None:
    events = ROOT / "events"
    ROOT.mkdir(parents=True, exist_ok=True)
    # Lands of other branches and --dismiss append too; each number must be used once.
    with (ROOT / "events.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        n = 0
        try:
            lines = events.read_text().splitlines()
            if lines:
                n = int(lines[-1].split()[0])
        except (OSError, ValueError, IndexError):
            pass
        with events.open("a") as f:
            f.write(f"{n + 1} {now()} {BRANCH} {state} {sha}\n")


def assign(entry: dict[str, Any], pairs: list[str]) -> None:
    for pair in pairs:
        key, _, value = pair.partition("=")
        if key == "failed_tests":
            entry[key] = [line for line in value.splitlines() if line]
        elif key == "rerun":
            entry[key] = value == "true"
        elif key in ("pid", "lost_reruns"):
            entry[key] = int(value)
        else:
            entry[key] = value or None


def start(pairs: list[str]) -> None:
    before = load()
    entry: dict[str, Any] = {
        "branch": BRANCH,
        "worktree": os.getcwd(),
        "pid": None,
        "sha": None,
        "commits": [],
        "files": [],
        "state": "running",
        "reason": None,
        "run_url": None,
        "failed_tests": [],
        "attribution": [],
        "rerun": False,
        "lost_reruns": 0,
        "started": now(),
        "finished": None,
        "log": None,
        "previous": None,
        "fix": None,
    }
    from_git(entry)
    assign(entry, pairs)
    if before:
        entry["previous"] = {
            k: before.get(k) for k in ("sha", "state", "reason", "failed_tests", "finished")
        }
        # Rebasing changes the shas, so a commit counts as the same one by its subject.
        old = {c["sha"] for c in before.get("commits", [])} | {before.get("sha")}
        old_subjects = {c["subject"] for c in before.get("commits", [])}
        if before.get("state") == "failed" and any(
            c["sha"] in old or c["subject"] in old_subjects for c in entry["commits"]
        ):
            why = ", ".join(before.get("failed_tests") or []) or before.get("reason") or "?"
            print(f"land: this land retries {(before.get('sha') or '?')[:SHORT]}: {why}")
    save(entry)
    event("running", entry["sha"])


def set_state(state: str, reason: str | None) -> None:
    entry = load()
    entry["state"] = state
    entry["reason"] = reason
    if state != "running":
        entry["finished"] = now()
    save(entry)
    event(state, entry.get("sha") or "-")


LINE_PREFIX = re.compile(r"^(?:[^\t]*\t){2}")
TIMESTAMP = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s?")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
PYTEST = re.compile(r"^(?:FAILED|ERROR) (\S+\.py(?:::.+?)?)(?: - .*)?$")
VITEST = re.compile(r"^\s*FAIL\s+(\S.* > .*\S)\s*$")
# Playwright's "[chromium] \u203a e2e/smoke.spec.ts:14:5 \u203a title \u2500\u2500", maybe after
# "##[error]  1) ", recorded as "e2e/smoke.spec.ts:14 \u203a title".
PLAYWRIGHT = re.compile(
    r"^(?:##\[error\])?\s*(?:\d+\)\s+)?(?:\[[^\]]+\] \u203a )?"
    r"(\S+\.\w+):(\d+):\d+ \u203a (.+?)[\s\u2500]*$"
)
# A column (ruff) or ": error:" (mypy), so pytest's "file.py:12: AssertionError" doesn't count.
LINT = re.compile(r"^\s*(?:--> )?([\w./-]+\.\w+):(\d+)(?::\d+(?::|$)|: error:)")


def parse(text: str) -> list[str]:
    ids: list[str] = []
    for raw in text.splitlines():
        line = TIMESTAMP.sub("", LINE_PREFIX.sub("", ANSI.sub("", raw)))
        found = None
        if m := PYTEST.match(line):
            found = m.group(1).strip()
        elif m := VITEST.match(line):
            found = m.group(1)
        elif m := PLAYWRIGHT.match(line):
            found = f"{m.group(1)}:{m.group(2)} \u203a {m.group(3)}"
        elif m := LINT.match(line):
            found = f"{m.group(1)}:{m.group(2)}"
        if found and found not in ids:
            ids.append(found)
    return ids


def attribute(main_log: str | None) -> None:
    entry = load()
    on_main = set(parse(Path(main_log).read_text())) if main_log else set()
    previous = entry.get("previous") or {}
    earlier = (
        set(previous.get("failed_tests") or []) if previous.get("state") == "failed" else set()
    )
    new_in = ",".join(c["sha"][:SHORT] for c in entry.get("commits", []))
    labels = []
    for test in entry.get("failed_tests", []):
        if test in on_main:
            label = "also failing on main (not this change)"
        elif test in earlier:
            label = f"same as the earlier failure of {(previous.get('sha') or '?')[:SHORT]}"
        else:
            label = f"new in {new_in}"
        labels.append({"test": test, "label": label})
        print(f"  {test}: {label}")
    entry["attribution"] = labels
    save(entry)


def flakes() -> None:
    entry = load()
    sha = (entry.get("sha") or "-")[:SHORT]
    with (ROOT / "flakes").open("a") as f:
        for test in entry.get("failed_tests") or ["(no test ids)"]:
            f.write(f"{now()} {BRANCH} {sha} {test}\n")


def alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


# Every land holds the push lock, so a live pid without it is a reused one (after a WSL crash).
def lock_held() -> bool:
    lock = os.environ.get("TEKY_PUSH_LOCK") or str(Path.home() / ".cache/teky/push.lock")
    try:
        fd = os.open(lock, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def dismiss() -> None:
    entry = load()
    if not entry:
        sys.exit(f"land-ledger: no ledger entry for {BRANCH}")
    pid = entry.get("pid")
    if entry.get("state") == "running" and alive(pid) and lock_held():
        sys.exit(f"land-ledger: the land of {BRANCH} is still running (pid {pid})")
    ENTRY.unlink()
    event("dismissed", entry.get("sha") or "-")
    print(f"land: dismissed the ledger entry for {BRANCH}")


def main(argv: list[str]) -> None:
    cmd, args = argv[0], argv[1:]
    if cmd == "parse":
        print("\n".join(parse(sys.stdin.read())))
        return
    if not BRANCH or not str(ROOT):
        sys.exit("land-ledger: LAND_DIR and LAND_BRANCH must be set")
    if cmd == "start":
        start(args)
    elif cmd == "refresh":
        entry = load()
        from_git(entry)
        save(entry)
    elif cmd == "set":
        entry = load()
        assign(entry, args)
        save(entry)
    elif cmd == "state":
        set_state(args[0], (args[1] if len(args) > 1 else "") or None)
    elif cmd == "attribute":
        attribute(args[0] if args else None)
    elif cmd == "flakes":
        flakes()
    elif cmd == "dismiss":
        dismiss()
    else:
        sys.exit(f"land-ledger: unknown command {cmd}")


if __name__ == "__main__":
    main(sys.argv[1:])
