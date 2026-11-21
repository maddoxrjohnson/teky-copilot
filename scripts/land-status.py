"""Reads back what scripts/land.sh left in the land ledger (see land-ledger.py), for
scripts/land-status.sh. Stdlib only, like land-ledger.py. Run from a checkout of the repo:

  report text|brief|json      what needs looking at; exits 1 if anything does
  main-health [--fresh]       main's red run and failing tests, if it is red; exits 0 green,
                              10 red, 3 unknown (gh unreachable)
  hook EVENT SESSION_ID       a Claude Code hook's output for that session, if any

The ledger directory comes from LAND_DIR, the push lock from TEKY_PUSH_LOCK.
"""

import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("LAND_DIR") or Path.home() / ".cache/teky/land")
HERE = Path(__file__).resolve().parent
HEALTH = ROOT / "cache" / "main-health.json"
HEALTH_TTL_S = 600
UNKNOWN_TTL_S = 120
LOCK = Path(os.environ.get("TEKY_PUSH_LOCK") or Path.home() / ".cache/teky/push.lock")
FLAKE_DAYS = 14
# The hooks show a cached red main for this long before trusting it less than nothing.
HEALTH_STALE_S = 3600
SHORT = 12
RED = ("failure", "timed_out")
RUN_JQ = '.[] | "\\(.createdAt)|\\(.databaseId)|\\(.conclusion)|\\(.url)"'
MAX_EVENTS = 10
MAX_TESTS = 5
HOOK_GH_S = float(os.environ.get("TEKY_LAND_HOOK_GH_S") or 10)
RED_EXIT, UNKNOWN_EXIT = 10, 3

Entry = dict[str, Any]


def git(*args: str) -> str | None:
    try:
        r = subprocess.run(["git", *args], check=False, capture_output=True, text=True)
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


# A hook sets a total budget for gh, so a slow GitHub can't hold up the session.
gh_budget: dict[str, float] = {}


def gh(*args: str) -> str | None:
    timeout = 60.0
    if "deadline" in gh_budget:
        timeout = min(timeout, gh_budget["deadline"] - time.monotonic())
        if timeout <= 0:
            return None
    try:
        # Its own session, so a timeout kills gh's children too and nothing holds the pipe open.
        proc = subprocess.Popen(
            ["gh", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        return None
    return out if proc.returncode == 0 else None


def parse_tests(log: str) -> list[str]:
    r = subprocess.run(
        [sys.executable, "-I", str(HERE / "land-ledger.py"), "parse"],
        check=False,
        input=log,
        capture_output=True,
        text=True,
    )
    return [line for line in r.stdout.splitlines() if line]


def entry_path(branch: str) -> Path:
    return ROOT / (re.sub(r"[^A-Za-z0-9._-]", "-", branch) + ".json")


def read_json(path: Path) -> Entry | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(text)
    tmp.replace(path)


def entries() -> list[Entry]:
    found = []
    for path in sorted(ROOT.glob("*.json")):
        if not path.name.startswith(".") and (entry := read_json(path)):
            found.append(entry)
    return found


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


def lock_held() -> bool:
    try:
        fd = os.open(LOCK, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


# Every land holds the push lock, so a live pid without it is a reused one (after a WSL crash).
def is_running(entry: Entry) -> bool:
    return entry.get("state") == "running" and alive(entry.get("pid")) and lock_held()


def is_interrupted(entry: Entry) -> bool:
    state = entry.get("state")
    return state == "interrupted" or (state == "running" and not is_running(entry))


def advice(entry: Entry) -> str:
    reason = entry.get("reason")
    if reason == "tests":
        return "fix it before new work"
    if reason == "rebase":
        return "rebase it by hand, then land again"
    if reason == "main-red":
        return "land again after main is green"
    return "land again"


def short(sha: Any) -> str:
    return str(sha or "?")[:SHORT]


# --- main health ---


def runs(event: str, status: str, limit: int) -> list[dict[str, str]] | None:
    out = gh(
        "run", "list", "--workflow", "ci.yml", "--branch", "main", "--status", status,
        "--event", event, "--limit", str(limit),
        "--json", "createdAt,databaseId,conclusion,url", "--jq", RUN_JQ,
    )  # fmt: skip
    if out is None:
        return None
    found = []
    for line in out.splitlines():
        parts = line.strip().split("|")
        if len(parts) >= 3 and parts[0]:
            url = parts[3] if len(parts) > 3 else ""
            found.append({"created": parts[0], "id": parts[1], "conclusion": parts[2], "url": url})
    return found


def fetch_health() -> Entry:
    # Main's push runs mostly pass straight through the queue in seconds, so only a full run
    # (nightly or manual) says main is green; a push run that failed outright still says red.
    full = []
    for event in ("schedule", "workflow_dispatch"):
        got = runs(event, "completed", 5)
        if got is None:
            return save_health({"state": "unknown", "checked": time.time()})
        full += [r for r in got if r["conclusion"] in ("success", *RED)]
    pushes = runs("push", "failure", 1)
    if pushes is None:
        return save_health({"state": "unknown", "checked": time.time()})
    full.sort(key=lambda r: r["created"], reverse=True)
    latest = full[0] if full else None
    red = latest if latest and latest["conclusion"] in RED else None
    for push in pushes:
        if push["conclusion"] in RED and (latest is None or push["created"] > latest["created"]):
            red = push
    health: Entry = {
        "state": "green",
        "checked": time.time(),
        "run_url": (latest or {}).get("url") or None,
        "run_id": (latest or {}).get("id"),
        "failing_tests": [],
    }
    if red:
        log = gh("run", "view", red["id"], "--log-failed") or ""
        health.update(
            state="red",
            run_url=red["url"] or None,
            run_id=red["id"],
            failing_tests=parse_tests(log),
        )
    return save_health(health)


def save_health(health: Entry) -> Entry:
    with contextlib.suppress(OSError):
        write_atomic(HEALTH, json.dumps(health, indent=2) + "\n")
    return health


def cached_health(max_age: float) -> Entry | None:
    health = read_json(HEALTH)
    try:
        age = time.time() - float(health.get("checked") or 0) if health else max_age
    except (TypeError, ValueError):
        return None
    if health and health.get("state") == "unknown":
        max_age = min(max_age, UNKNOWN_TTL_S)
    return health if health and age < max_age else None


def main_health(fresh: bool) -> Entry:
    return (None if fresh else cached_health(HEALTH_TTL_S)) or fetch_health()


def run_name(health: Entry) -> str:
    return str(health.get("run_url") or f"run {health.get('run_id') or '?'}")


def red_line(health: Entry) -> str:
    tests = health.get("failing_tests") or []
    return f"main red: {run_name(health)}, failing {listed(tests) if tests else '(see the run)'}"


# --- the report ---


def worktrees() -> list[dict[str, str | None]]:
    out = git("worktree", "list", "--porcelain") or ""
    trees: list[dict[str, str | None]] = []
    for block in out.strip().split("\n\n"):
        tree: dict[str, str | None] = {"path": None, "head": None, "branch": None}
        for line in block.splitlines():
            key, _, value = line.partition(" ")
            if key == "worktree":
                tree["path"] = value
            elif key == "HEAD":
                tree["head"] = value
            elif key == "branch":
                tree["branch"] = value.removeprefix("refs/heads/")
            elif key == "bare":
                tree["head"] = None
        if tree["path"] and tree["head"]:
            trees.append(tree)
    return trees


def history(ref: str) -> tuple[set[str], set[str]]:
    out = git("log", "-n", "2000", "--format=%H%x09%s", ref, "--") or ""
    shas, subjects = set(), set()
    for line in out.splitlines():
        sha, _, subject = line.partition("\t")
        shas.add(sha)
        subjects.add(subject)
    return shas, subjects


def found_in(commit: dict[str, Any], where: tuple[set[str], set[str]]) -> bool:
    return commit.get("sha") in where[0] or commit.get("subject") in where[1]


# Rebasing changes the shas, so a commit counts as the same one by its subject.
def resolved(entry: Entry, main: tuple[set[str], set[str]]) -> bool:
    commits = entry.get("commits") or []
    return bool(commits) and all(found_in(c, main) for c in commits)


def abandoned(
    entry: Entry, trees: list[dict[str, str | None]], main: tuple[set[str], set[str]]
) -> bool:
    commits = entry.get("commits") or []
    if not commits:
        return False
    head = next((t["head"] for t in trees if t["branch"] == entry.get("branch")), None)
    ref = head or f"refs/heads/{entry.get('branch')}"
    branch = (
        history(ref) if git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}") else (set(), set())
    )
    return not any(found_in(c, where) for c in commits for where in (branch, main))


def flaky() -> list[dict[str, Any]]:
    try:
        lines = (ROOT / "flakes").read_text().splitlines()
    except OSError:
        return []
    # The flakes file only grows, so a test fixed long ago mustn't stay flaky forever.
    since = datetime.fromtimestamp(time.time() - FLAKE_DAYS * 86400, UTC)
    cutoff = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    counts: Counter[str] = Counter()
    last: dict[str, str] = {}
    for line in lines:
        parts = line.split(" ", 3)
        if len(parts) == 4 and parts[0] >= cutoff and parts[3] != "(no test ids)":
            counts[parts[3]] += 1
            last[parts[3]] = max(last.get(parts[3], ""), parts[0])
    return [
        {"test": test, "count": n, "last": last[test]} for test, n in counts.most_common() if n >= 2
    ]


def elapsed(started: Any) -> str:
    try:
        then = datetime.strptime(str(started), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        return "?"
    minutes = int((datetime.now(UTC) - then).total_seconds() // 60)
    return f"{minutes // 60}h{minutes % 60:02d}m" if minutes >= 60 else f"{minutes}m"


def summary(entry: Entry) -> Entry:
    keys = (
        "branch", "sha", "state", "reason", "failed_tests", "attribution", "run_url", "log",
        "worktree", "pid", "files", "started", "finished", "fix", "commits",
    )  # fmt: skip
    return {k: entry.get(k) for k in keys}


def build() -> Entry:
    all_entries = entries()
    trees = worktrees()
    main_history = history("origin/main")
    failures, done, interrupted, running = [], [], [], []
    for entry in all_entries:
        if entry.get("state") == "failed" and resolved(entry, main_history):
            done.append(summary(entry))
        elif entry.get("state") == "failed":
            failures.append({**summary(entry), "abandoned": abandoned(entry, trees, main_history)})
        elif is_interrupted(entry):
            running_state = entry.get("state") == "running"
            interrupted.append(
                {
                    **summary(entry),
                    "pid_dead": running_state and not alive(entry.get("pid")),
                    "unlocked": running_state and alive(entry.get("pid")),
                }
            )
        elif entry.get("state") == "running":
            running.append({**summary(entry), "elapsed": elapsed(entry.get("started"))})
    landing = {e["branch"] for e in running}
    not_landed = []
    if git("rev-parse", "-q", "--verify", "origin/main^{commit}"):
        for tree in trees:
            if tree["branch"] in landing:
                continue
            subjects = (
                git("log", "--format=%s", f"origin/main..{tree['head']}") or ""
            ).splitlines()
            if subjects:
                not_landed.append(
                    {
                        "branch": tree["branch"],
                        "worktree": tree["path"],
                        "ahead": len(subjects),
                        "subjects": subjects[:5],
                    }
                )
    health = main_health(fresh=False)
    flakes = flaky()
    problems = bool(failures or interrupted or not_landed or flakes) or health["state"] == "red"
    return {
        "ok": not problems,
        "ledger": str(ROOT),
        "failures": failures,
        "resolved": done,
        "interrupted": interrupted,
        "running": running,
        "not_landed": not_landed,
        "main": health,
        "flaky": flakes,
    }


def listed(tests: list[str], limit: int = 3) -> str:
    more = f" (+{len(tests) - limit} more)" if len(tests) > limit else ""
    return ", ".join(tests[:limit]) + more


def test_lines(entry: Entry, indent: str) -> list[str]:
    labels = {a["test"]: a["label"] for a in entry.get("attribution") or [] if "test" in a}
    return [
        f"{indent}{t}: {labels[t]}" if t in labels else f"{indent}{t}"
        for t in entry.get("failed_tests") or []
    ]


def brief(r: Entry) -> list[str]:
    lines = []
    for f in r["failures"]:
        tests = f["failed_tests"] or []
        line = f"land failed on {f['branch']} at {short(f['sha'])}: {f['reason'] or '?'}"
        line += f"; {listed(tests)}" if tests else ""
        line += f"; {f['run_url']}" if f["run_url"] else ""
        lines.append(line + ("; abandoned?" if f["abandoned"] else ""))
    for i in r["interrupted"]:
        lines.append(
            f"land interrupted on {i['branch']} at {short(i['sha'])}: "
            f"rerun scripts/land.sh from {i['worktree'] or 'its worktree'}"
        )
    if r["main"]["state"] == "red":
        lines.append(red_line(r["main"]))
    for n in r["not_landed"]:
        lines.append(
            f"{n['ahead']} commit(s) on {n['branch'] or '(detached)'} not landed ({n['worktree']})"
        )
    for f in r["flaky"]:
        lines.append(f"flaky: {f['test']} ({f['count']}x): queue a tests-only fix")
    return lines


def health_line(health: Entry) -> str:
    if health["state"] == "red":
        return red_line(health)
    if health["state"] == "green":
        return f"main green: {run_name(health) if health.get('run_url') else 'no full run yet'}"
    return "main health unknown (gh unreachable)"


def failure_lines(f: Entry) -> list[str]:
    mark = " (abandoned?: its commits are on neither its branch nor main)"
    out = [
        f"  {f['branch']} at {short(f['sha'])}: {f['reason'] or '?'}, "
        f"finished {f['finished'] or '?'}{mark if f['abandoned'] else ''}"
    ]
    out += test_lines(f, "    ")
    out += [f"    run: {f['run_url']}"] if f["run_url"] else []
    out += [f"    log: {f['log']}"] if f["log"] else []
    if f["abandoned"]:
        out.append(f"    drop it with scripts/land-status.sh --dismiss {f['branch']}")
    return out


def text(r: Entry) -> list[str]:
    out = [f"Land status (ledger {r['ledger']})", health_line(r["main"])]
    if r["failures"]:
        out.append("Open failures:")
        for f in r["failures"]:
            out += failure_lines(f)
    if r["resolved"]:
        out.append("Failed, since landed:")
        for f in r["resolved"]:
            out.append(f"  {f['branch']} at {short(f['sha'])}: resolved on main ({f['reason']})")
    if r["interrupted"]:
        out.append("Interrupted:")
        for i in r["interrupted"]:
            why = (
                f"pid {i['pid']} is gone"
                if i["pid_dead"]
                else f"pid {i['pid']} doesn't hold the push lock"
                if i["unlocked"]
                else "stopped by a signal"
            )
            out.append(f"  {i['branch']} at {short(i['sha'])} ({why}), started {i['started']}")
            out.append(f"    rerun scripts/land.sh from {i['worktree'] or 'its worktree'}")
            out += [f"    log: {i['log']}"] if i["log"] else []
    if r["running"]:
        out.append("Running:")
        for g in r["running"]:
            out.append(f"  {g['branch']} at {short(g['sha'])}, {g['elapsed']} so far")
            out += [f"    run: {g['run_url']}"] if g["run_url"] else []
            out += [f"    files: {' '.join(g['files'] or [])}"] if g["files"] else []
    if r["not_landed"]:
        out.append("Committed but not landed:")
        for n in r["not_landed"]:
            out.append(
                f"  {n['branch'] or '(detached)'}: {n['ahead']} commit(s) in {n['worktree']}"
            )
            out += [f"    {s}" for s in n["subjects"]]
    if r["flaky"]:
        out.append("Flaky:")
        out += [f"  {f['test']} ({f['count']}x): queue a tests-only fix" for f in r["flaky"]]
    if r["ok"] and not r["running"]:
        out.append("Nothing to look at.")
    return out


def report(mode: str) -> int:
    r = build()
    if mode == "json":
        print(json.dumps(r, indent=2))
    elif mode == "brief":
        print("\n".join(brief(r)), end="\n" if not r["ok"] else "")
    else:
        print("\n".join(text(r)))
    return 0 if r["ok"] else 1


# --- hooks ---


def events() -> list[tuple[int, list[str]]]:
    try:
        lines = (ROOT / "events").read_text().splitlines()
    except OSError:
        return []
    found = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 5 and parts[0].isdigit():
            found.append((int(parts[0]), parts))
    return found


def describe(parts: list[str]) -> list[str]:
    _, when, branch, state, sha = parts[:5]
    head = f"land {state} on {branch} at {short(sha)} ({when})"
    entry = read_json(entry_path(branch))
    # The entry only describes this event if nothing has happened on the branch since.
    if not entry or entry.get("state") != state or (entry.get("sha") or "-") != sha:
        return [head]
    lines = [head + (f": {entry['reason']}" if entry.get("reason") else "")]
    tests = test_lines(entry, "  ")
    lines += tests[:MAX_TESTS] + (
        [f"  and {len(tests) - MAX_TESTS} more"] if len(tests) > MAX_TESTS else []
    )
    lines += [f"  run: {entry['run_url']}"] if entry.get("run_url") else []
    lines += [f"  log: {entry['log']}"] if entry.get("log") else []
    return lines


def reminders() -> list[str]:
    lines = []
    main_history = history("origin/main")
    for entry in entries():
        if entry.get("state") == "failed":
            if not resolved(entry, main_history):
                lines.append(f"open land failure on {entry.get('branch')}: {advice(entry)}")
        elif is_interrupted(entry):
            lines.append(
                f"interrupted land on {entry.get('branch')}: rerun scripts/land.sh from "
                f"{entry.get('worktree') or 'its worktree'}"
            )
    health = cached_health(HEALTH_STALE_S)
    if health and health.get("state") == "red":
        lines.append(red_line(health))
    return lines


def hook(event: str, session: str) -> None:
    gh_budget["deadline"] = time.monotonic() + HOOK_GH_S
    seen_file = ROOT / "seen" / session
    try:
        seen: int | None = int(seen_file.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        seen = None
    all_events = events()
    last = all_events[-1][0] if all_events else 0
    # Before the slow part, so a hook killed for taking too long doesn't show the same again.
    if seen != last:
        with contextlib.suppress(OSError):
            write_atomic(seen_file, f"{last}\n")
    lines: list[str] = []
    if event == "SessionStart":
        found = brief(build())
        lines = ["Land status:", *found] if found else []
    elif seen is not None:
        new = [parts for n, parts in all_events if n > seen]
        if len(new) > MAX_EVENTS:
            lines.append(f"({len(new) - MAX_EVENTS} older land events not shown)")
        for parts in new[-MAX_EVENTS:]:
            lines += describe(parts)
    if event == "UserPromptSubmit":
        lines += reminders()
    if lines:
        out = {
            "hookSpecificOutput": {"hookEventName": event, "additionalContext": "\n".join(lines)}
        }
        print(json.dumps(out))


def main(argv: list[str]) -> int:
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "report" and args and args[0] in ("text", "brief", "json"):
        return report(args[0])
    if cmd == "main-health":
        health = main_health(fresh="--fresh" in args)
        if health["state"] == "red":
            print(red_line(health))
            return RED_EXIT
        return UNKNOWN_EXIT if health["state"] == "unknown" else 0
    if cmd == "hook" and len(args) == 2:
        hook(args[0], args[1])
        return 0
    sys.exit(f"land-status: unknown command {' '.join(argv)}")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
