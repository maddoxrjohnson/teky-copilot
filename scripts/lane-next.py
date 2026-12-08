#!/usr/bin/env -S python3 -I
"""Picks the lane loop's next cycle: which lane, what it does, and what its agents need to know.
Stdlib only, like land-status.py. Prints one JSON object {lane, action, why, inputs}:

  fix-main      main is red: fix it, land with scripts/land.sh --fix "<why>"; nothing else starts
  fix-failure   the lane's last land failed on its own change: fix that, nothing new
  reland        rerun scripts/land.sh from the lane's worktree (interrupted, refused, CI trouble)
  wait          a land is in flight and no other lane has anything to do
  recheck       the lane's change landed: harness rechecks and the metric, before new work;
                targets are the items its landed new work went after, with their apps (lane A),
                or the numbers to read again (S and C), once every not_before has passed
  flake         a tests-only cycle for a test land-status calls flaky
  pause         two failed fixes for one failure, or the metric flat for two cycles: write it to
                .notes/refine/decisions.md, tell Maddox, append a "pause" line to the lane's ledger
  new           new work; round-robin over the lanes that have some. A queue item goes first;
                lane A's "[direct] ..." items come with direct=true; with no queue item S and C
                self-pick (item null, pick true, picked_before: their earlier picks)
  dependabot    lane deps' new work: land one open Dependabot PR through land-dependabot.sh
  close-pr      a deps land went in: confirm it is on main, then close its PR
  ask           Dependabot PRs that need Maddox's OK: ask him once, in decisions.md
  idle          nothing to do

usage: scripts/lane-next.py [--status FILE] [--lanes DIR] [--prs FILE] [--now ISO]
                           [--persona quinn]
  --status FILE   scripts/land-status.sh --json output (default: run it)
  --lanes DIR     the lane ledgers (default: .notes/lanes)
  --prs FILE      the open Dependabot PRs as gh pr list --json prints them, - for stdin (default:
                  ask gh; when that fails there are none)
  --now ISO       the time to decide at (default: now), for tests
  --persona quinn  lane A's new work, other than [direct] items, is on Quinn's practice harness
                  (persona "quinn" in its inputs)

A lane's ledger is DIR/<lane>.jsonl, one JSON object per cycle that ran, oldest first (wait and
idle run nothing and get no line):
  ts             "2026-11-21T07:00:00Z", when the cycle ended
  action         the action it ran, or "pause" / "resume" (a paused lane gets nothing until resume)
  item           what it worked on: the queue item for new, the test for flake, "#N@<oid>" (the
                 PR and the first 12 of its head oid) for dependabot, ask and close-pr, and for
                 fix-main, fix-failure and reland the inputs' failure key
  land           "started" when it started a land, else null
  land_pid       that land.sh's pid: the lane counts as landing while it lives, since land.sh
                 writes nothing to the land ledger while it waits for the push lock
  main_run_id    for fix-main: the inputs' run_id, so its land isn't taken for a failed fix
                 while main's next full run is still to come
  recheck_ids    applications to recheck once that land is in
  targets        S and C: the numbers a recheck reads, [{"metric", "before", "sha", ...}], an S
                 one with "not_before" (ISO UTC), the earliest its recheck may run
  pick           true on a self-picked new cycle's line
  persona        "quinn" when the cycle worked Quinn's practice harness (none: Maddox's); each
                 persona's landed changes are rechecked on its own harness
  outcome        how the cycle ended ("needs_ratings", "nothing_fixable", "no_item", "decision"
                 after a self-pick back the lane's next self-pick off for BACKOFF)
  metric_before, metric_after   the lane metric around the change (a recheck fills them)
  tokens, agents output tokens and agents the cycle used
Only the lanes in LANES and lanes with a ledger file are the loop's; other lane/* branches are
people's. The items ("- ...") in DIR/<lane>-queue.md go first; with none, lane A picks from the
practice report and S and C self-pick from their reports. An item a new cycle already took isn't
handed out again; the cycle ticks it ("- [x]") when it is done.

Lane deps works the open Dependabot PRs, oldest first, one per cycle. It lands grouped minor and
patch PRs (a minor-and-patch-* branch, not under dependabot/docker/) by itself; any other PR waits
until DIR/deps-queue.md has an item "- #N" for it. A PR Dependabot pushes again is a new item. Deps
never gets fix-main or fix-failure, and a red main or a flake never falls to it as the last lander.
"""

import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
DEPS = "deps"
LANES = ("access", "sources", "scoring", DEPS)
ALWAYS_WORK = {"access", "sources", "scoring"}
SELF_PICK = {"sources", "scoring"}
DIRECT = "[direct]"
# A self-pick that found nothing to do (too few ratings, nothing fixable, a question for Maddox)
# would find the same thing again on the next tick.
BACKOFF = timedelta(hours=12)
BACKOFF_OUTCOMES = ("needs_ratings", "nothing_fixable", "no_item", "decision")
MAX_ATTEMPTS = 2
FLAT_CYCLES = 2
LOG_TAIL = 40
FIX_ACTIONS = ("fix-main", "fix-failure", "reland")
NOT_CYCLES = ("wait", "idle")
# Land failures that say nothing against the change itself, so the land is just tried again.
RETRY_REASONS = (
    "main-red",
    "fetch",
    "push",
    "main-moved",
    "no-run",
    "gh-unreachable",
    "runner-down",
)
ON_MAIN = "also failing on main"

# Who owns a failing test or file: the spec's Phase 2 "Owns" lists, matched as path fragments.
# Most specific lanes first, since lane A's apply/ and extension/ fragments are the broadest.
OWNERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("scoring", ("scoring", "title_triage", "preferences")),
    (
        "sources",
        (
            "tests/ingest/", "teky/ingest/", "feed_ingest", "watchlist", "ats_linking",
            "board_polling", "board_search", "source_report", "ingestion", "ats/resolver",
            "test_resolver", "ats/discovery", "test_discovery", "worker/test_ingest",
            "api/test_ingest",
        ),
    ),
    (
        "access",
        (
            "tests/apply/", "teky/apply/", "services/applying/", "test_applying", "ats_accounts",
            "sign_ins", "security_codes", "harness", "practice", "descriptions", "reapplying",
            "confirmations", "copilot", "extension/", "src/page/",
        ),
    ),
)  # fmt: skip

Entry = dict[str, Any]


def path_of(test: str) -> str:
    # pytest "a.py::t", vitest "a.ts > t", playwright "a.ts:12 \u203a t", lint "a.py:12"
    head = re.split("::| > | \u203a ", test, maxsplit=1)[0]
    return re.sub(r":\d+$", "", head.strip())


def owner(test: str) -> str | None:
    path = path_of(test)
    for lane, fragments in OWNERS:
        if any(f in path for f in fragments):
            return lane
    return None


def owner_of(tests: list[str]) -> str | None:
    counts = Counter(o for t in tests if (o := owner(t)))
    if not counts:
        return None
    top = max(counts.values())
    # A tie goes to the first failing test's lane.
    return next(o for t in tests if (o := owner(t)) and counts[o] == top)


def lane_of(branch: Any) -> str | None:
    name = str(branch or "")
    return name.removeprefix("lane/") if name.startswith("lane/") and len(name) > 5 else None


def read_ledger(path: Path) -> list[Entry]:
    try:
        text = path.read_text()
    except OSError:
        return []
    lines = []
    for raw in text.splitlines():
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if isinstance(line, dict):
            lines.append(line)
    return lines


def queue_items(path: Path) -> list[str]:
    try:
        text = path.read_text()
    except OSError:
        return []
    items = []
    for raw in text.splitlines():
        m = re.match(r"\s*[-*]\s+(?:\[( |x|X)\]\s*)?(.+)", raw)
        if m and m.group(1) not in ("x", "X"):
            items.append(m.group(2).strip())
    return items


def tail(path: Any) -> list[str]:
    try:
        return Path(str(path)).read_text(errors="replace").splitlines()[-LOG_TAIL:]
    except (OSError, ValueError):
        return []


def since_resume(ledger: list[Entry]) -> list[Entry]:
    for i in range(len(ledger) - 1, -1, -1):
        if ledger[i].get("action") == "resume":
            return ledger[i + 1 :]
    return ledger


def paused(ledger: list[Entry]) -> bool:
    actions = [line.get("action") for line in ledger if line.get("action") in ("pause", "resume")]
    return bool(actions) and actions[-1] == "pause"


# Fix cycles in a row, at the end of the ledger, that went after this same failure.
def attempts(ledger: list[Entry], key: str) -> int:
    n = 0
    for line in reversed(ledger):
        if line.get("action") in NOT_CYCLES:
            continue
        if line.get("action") not in FIX_ACTIONS or line.get("item") != key:
            break
        n += 1
    return n


def land_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    # A pid the system has since given to something else isn't the land.
    try:
        return b"land.sh" in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return not Path("/proc/self").exists()


def last_land(ledger: list[Entry]) -> Entry | None:
    return next((line for line in reversed(ledger) if line.get("land") == "started"), None)


def parse_ts(value: Any) -> datetime | None:
    try:
        ts = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def self_picks(ledger: list[Entry]) -> list[Entry]:
    return [line for line in since_resume(ledger) if line.get("pick") is True]


def backed_off(ledger: list[Entry], now: datetime) -> bool:
    picks = self_picks(ledger)
    if not picks or picks[-1].get("outcome") not in BACKOFF_OUTCOMES:
        return False
    ts = parse_ts(picks[-1].get("ts"))
    return ts is not None and now - ts < BACKOFF


def last_cycle_ts(ledger: list[Entry]) -> str:
    return max((str(line.get("ts") or "") for line in ledger), default="")


def persona_of(lines: list[Entry]) -> list[str | None]:
    found, last_new = [], None
    for line in lines:
        if line.get("action") == "new":
            last_new = line.get("persona")
        # A reland or fix-failure lands the new work before it, so it is that work's harness's.
        if "persona" not in line and line.get("action") in ("reland", "fix-failure"):
            found.append(last_new)
        else:
            found.append(line.get("persona"))
    return found


def pending_recheck(ledger: list[Entry], persona: str | None = None) -> list[Entry] | None:
    lines = since_resume(ledger)
    lines = [line for line, p in zip(lines, persona_of(lines), strict=True) if p == persona]
    started = [i for i, line in enumerate(lines) if line.get("land") == "started"]
    if not started:
        return None
    rechecked = [i for i, line in enumerate(lines) if line.get("action") == "recheck"]
    if rechecked and rechecked[-1] > started[-1]:
        return None
    since = lines[rechecked[-1] + 1 if rechecked else 0 :]
    # Fixes to main, relands and flake fixes alone change nothing a recheck would measure, nor
    # does new work that committed nothing.
    changed = (
        line.get("action") == "new" and (line.get("sha") or line.get("land") == "started")
        for line in since
    )
    if not any(changed) and not any(line.get("recheck_ids") for line in since):
        return None
    return since


def target_key(target: Entry) -> tuple[Any, ...]:
    return tuple(target.get(k) for k in ("sha", "metric", "source", "pool"))


# S and C: the numbers landed work set out to move that no recheck line has read yet.
def pending_targets(ledger: list[Entry]) -> list[Entry]:
    pending: dict[tuple[Any, ...], Entry] = {}
    for line in since_resume(ledger):
        targets = [t for t in line.get("targets") or [] if isinstance(t, dict)]
        if line.get("action") == "recheck":
            for t in targets:
                pending.pop(target_key(t), None)
        elif line.get("land") == "started":
            pending.update((target_key(t), t) for t in targets)
    return list(pending.values())


def due(target: Entry, now: datetime) -> bool:
    ts = parse_ts(target.get("not_before")) if target.get("not_before") else None
    return ts is None or now >= ts


def metric_flat(ledger: list[Entry]) -> bool:
    measured = [
        line
        for line in since_resume(ledger)
        if isinstance(line.get("metric_before"), int | float)
        and isinstance(line.get("metric_after"), int | float)
    ][-FLAT_CYCLES:]
    return len(measured) == FLAT_CYCLES and all(
        line["metric_after"] <= line["metric_before"] for line in measured
    )


def last_lander(ledgers: dict[str, list[Entry]]) -> str | None:
    best, when = None, ""
    for lane, ledger in ledgers.items():
        if lane == DEPS:
            continue
        for line in ledger:
            ts = str(line.get("ts") or "")
            if line.get("land") == "started" and ts > when:
                best, when = lane, ts
    return best


def failure_key(entry: Entry) -> str:
    return f"{entry.get('reason') or '?'}:{','.join(sorted(entry.get('failed_tests') or []))}"


@dataclass
class Lanes:
    status: Entry
    lanes: list[str]
    ledger: dict[str, list[Entry]]
    queues: dict[str, list[str]]
    held: set[str]
    failures: dict[str, Entry]
    interrupted: dict[str, Entry]
    running: dict[str, Entry]
    not_landed: dict[str, Entry]
    prs: list[Entry]
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    persona: str | None = None

    @property
    def open(self) -> list[str]:
        return [lane for lane in self.lanes if lane not in self.held]


def out(lane: str | None, action: str, why: str, **inputs: Any) -> Entry:
    return {"lane": lane, "action": action, "why": why, "inputs": inputs}


def pause_for(lane: str, key: str, why: str) -> Entry:
    why = f"{why}; {MAX_ATTEMPTS} fixes failed, so it goes to Maddox"
    return out(lane, "pause", why, failure=key)


def land_args(entry: Entry) -> list[str]:
    return ["--fix", str(entry["fix"])] if entry.get("fix") else []


# A fix-main land that went in leaves main red until main's next full run finishes.
def fix_landed(c: Lanes, lane: str, key: str, run_id: Any) -> bool:
    fixed = last_land(c.ledger[lane])
    return (
        fixed is not None
        and fixed.get("action") == "fix-main"
        and fixed.get("item") == key
        and fixed.get("main_run_id") is not None
        and str(fixed.get("main_run_id")) == str(run_id)
        and lane not in c.failures
        and lane not in c.interrupted
        and lane not in c.not_landed
    )


def main_red(c: Lanes) -> Entry | None:
    main = c.status.get("main") or {}
    if main.get("state") != "red":
        return None
    tests = list(main.get("failing_tests") or [])
    lane = owner_of(tests) or last_lander(c.ledger) or LANES[0]
    key = "main:" + ",".join(sorted(tests))
    why = f"main is red ({', '.join(tests[:3]) or 'no test ids'})"
    fixing = next((e for e in c.status.get("running") or [] if e.get("fix")), None)
    waiting = None
    if fixing:
        lane, waiting = lane_of(fixing.get("branch")) or lane, f"{why} and its fix is landing"
    elif lane in c.running:
        waiting = f"{why}; its lane's land has to finish first"
    elif lane not in c.held and fix_landed(c, lane, key, main.get("run_id")):
        waiting = f"{why}; its fix landed, main's next full run will tell"
    if waiting:
        return out(lane, "wait", waiting)
    if lane in c.held:
        return out(None, "idle", f"{why} and its lane {lane} is paused, waiting on Maddox")
    tried = attempts(c.ledger[lane], key)
    if tried >= MAX_ATTEMPTS:
        return pause_for(lane, key, why)
    failed = c.failures.get(lane) or {}
    pending = c.not_landed.get(lane) or {}
    return out(
        lane,
        "fix-main",
        f"{why}; nothing else starts until it's green",
        failure=key,
        attempt=tried + 1,
        failing_tests=tests,
        run_url=main.get("run_url"),
        run_id=main.get("run_id"),
        # land.sh --fix lands the whole branch, so the fix starts from main, not the lane's work.
        start_from="origin/main",
        worktree=(failed or c.interrupted.get(lane) or pending).get("worktree"),
        unlanded=pending.get("subjects") or [],
        last_fix={k: failed.get(k) for k in ("sha", "reason", "failed_tests", "attribution", "log")}
        | {"log_tail": tail(failed.get("log"))}
        if failed
        else None,
        land_args=["--fix", "<why>"],
    )


def failed_land(c: Lanes) -> Entry | None:
    for lane in c.open:
        f = c.failures.get(lane)
        if not f:
            continue
        key = failure_key(f)
        if f.get("abandoned"):
            why = (
                f"the failed land on {f.get('branch')} has its commits on neither its branch nor "
                "main; Maddox decides whether to dismiss it"
            )
            return out(lane, "pause", why, failure=key)
        tests = list(f.get("failed_tests") or [])
        labels = [str(a.get("label") or "") for a in f.get("attribution") or []]
        on_main = bool(tests) and len(labels) == len(tests) and all(ON_MAIN in x for x in labels)
        if on_main:
            action, why = "reland", "its failing tests failed on main too, and main isn't red now"
        elif f.get("reason") in RETRY_REASONS:
            action, why = "reland", f"its land failed with {f.get('reason')}, not on the change"
        elif lane == DEPS:
            why = f"Dependabot PR's land failed: {f.get('reason') or '?'}; Maddox decides"
            return out(lane, "pause", why, failure=key)
        else:
            action, why = "fix-failure", f"its land failed: {f.get('reason') or '?'}"
        tried = attempts(c.ledger[lane], key)
        if tried >= MAX_ATTEMPTS:
            return pause_for(lane, key, why)
        return out(
            lane,
            action,
            why,
            failure=key,
            attempt=tried + 1,
            branch=f.get("branch"),
            worktree=f.get("worktree"),
            sha=f.get("sha"),
            reason=f.get("reason"),
            failed_tests=tests,
            attribution=f.get("attribution") or [],
            commits=f.get("commits") or [],
            run_url=f.get("run_url"),
            log=f.get("log"),
            log_tail=tail(f.get("log")) if action == "fix-failure" else [],
            land_args=land_args(f),
        )
    return None


def interrupted_land(c: Lanes) -> Entry | None:
    for lane in c.open:
        i = c.interrupted.get(lane)
        if not i:
            continue
        key = f"interrupted:{i.get('sha') or '?'}"
        if attempts(c.ledger[lane], key) >= MAX_ATTEMPTS:
            return pause_for(lane, key, "its land keeps getting interrupted")
        return out(
            lane,
            "reland",
            "its land was interrupted",
            failure=key,
            branch=i.get("branch"),
            worktree=i.get("worktree"),
            sha=i.get("sha"),
            log=i.get("log"),
            land_args=land_args(i),
        )
    return None


def unlanded(c: Lanes) -> Entry | None:
    for lane in c.open:
        n = c.not_landed.get(lane)
        if not n or lane in c.running:
            continue
        key = "not-landed:" + ",".join(n.get("subjects") or [])
        if attempts(c.ledger[lane], key) >= MAX_ATTEMPTS:
            return pause_for(lane, key, "its commits never start landing")
        return out(
            lane,
            "reland",
            f"{n.get('ahead')} commit(s) on {n.get('branch')} with no land",
            failure=key,
            branch=n.get("branch"),
            worktree=n.get("worktree"),
            subjects=n.get("subjects") or [],
            land_args=[],
        )
    return None


def recheck(c: Lanes) -> Entry | None:
    for lane in c.open:
        if lane in c.running:
            continue
        numbers = pending_targets(c.ledger[lane]) if lane in SELF_PICK else []
        if numbers:
            # An S number counts a week of jobs: until then the lane goes on with new work.
            ready = [t for t in numbers if due(t, c.now)]
            if not ready:
                continue
            why = "its change landed; read its numbers again"
            return out(lane, "recheck", why, recheck_ids=[], command=None, targets=ready)
        if lane in SELF_PICK:
            # S and C measure only through numbers recorded at land time; a change without any
            # has nothing a recheck could read.
            continue
        for persona in (None, "quinn"):
            if (lines := pending_recheck(c.ledger[lane], persona)) is not None:
                break
        if lines is None:
            continue
        ids: list[str] = []
        for line in lines:
            ids += [i for i in line.get("recheck_ids") or [] if i not in ids]
        cmd = None
        if ids:
            harness = "--remote --persona quinn" if persona else "--remote"
            cmd = f"scripts/practice.sh {harness} run --n 0 " + " ".join(
                f"--recheck {i}" for i in ids
            )
        # The stops the landed new work went after: the lane's metric is how many of them are gone.
        targets = [
            {"item": line["item"], "recheck_ids": list(line.get("recheck_ids") or [])}
            for line in lines
            if line.get("action") == "new" and line.get("land") == "started" and line.get("item")
        ]
        # The landed shas name the recheck's log: a same-day recheck of the same apps after a
        # follow-up fix must not reuse the earlier run's finished log.
        shas = [str(line["sha"]) for line in lines if line.get("sha")]
        return out(
            lane,
            "recheck",
            "its change landed",
            recheck_ids=ids,
            command=cmd,
            targets=targets,
            shas=shas,
            **({"persona": persona} if persona else {}),
        )
    return None


def flake(c: Lanes) -> Entry | None:
    for f in c.status.get("flaky") or []:
        test, count = str(f.get("test")), f.get("count") or 0
        lane = owner(test) or last_lander(c.ledger) or LANES[0]
        if lane in c.held or lane in c.running:
            continue
        # Any lane's fix counts: an unowned test's lane changes with each new lander. The flake
        # list only spans two weeks, so a fix is matched by time where land-status gives one.
        last = f.get("last")
        done = any(
            line.get("action") == "flake"
            and line.get("item") == test
            and (
                str(line.get("ts") or "") >= str(last)
                if last
                else (line.get("count") or 0) >= count
            )
            for ledger in c.ledger.values()
            for line in ledger
        )
        if not done:
            return out(lane, "flake", f"{test} flaked {count} times", item=test, count=count)
    return None


def auto_lands(head: str) -> bool:
    return not head.startswith("dependabot/docker/") and head.rsplit("/", 1)[-1].startswith(
        "minor-and-patch-"
    )


def approved(c: Lanes, pr: Entry) -> bool:
    return any(i.split()[:1] == [f"#{pr['pr']}"] for i in c.queues.get(DEPS) or [])


def deps_items(c: Lanes, action: str) -> set[Any]:
    return {line.get("item") for line in c.ledger.get(DEPS, []) if line.get("action") == action}


def deps_close(c: Lanes) -> Entry | None:
    if DEPS not in c.open or DEPS in c.running:
        return None
    if any(DEPS in s for s in (c.failures, c.interrupted, c.not_landed)):
        return None
    # The last land is the PR's own line, or a reland of the PR line before it.
    started = [line for line in c.ledger[DEPS] if line.get("land") == "started"]
    while started and started[-1].get("action") == "reland":
        started.pop()
    if not started or started[-1].get("action") != "dependabot":
        return None
    item = started[-1].get("item")
    # By the whole item: a PR pushed again since is new work, landed or found on main anew.
    pr = next((p for p in c.prs if p["item"] == item), None)
    if pr is None or item in deps_items(c, "close-pr"):
        return None
    why = f"PR #{pr['pr']}'s land went in; confirm it is on main and close the PR"
    return out(DEPS, "close-pr", why, pr=pr["pr"], item=item, title=pr["title"])


def deps_ask(c: Lanes) -> Entry | None:
    if DEPS not in c.open:
        return None
    # By number: a pending major rebased after another PR landed is the same question.
    asked = {str(i).split("@")[0] for i in deps_items(c, "ask")}
    ask = [
        {k: p[k] for k in ("pr", "title", "head", "url", "item")}
        for p in c.prs
        if not auto_lands(p["head"]) and not approved(c, p) and f"#{p['pr']}" not in asked
    ]
    if not ask:
        return None
    why = f"{len(ask)} Dependabot PR(s) need Maddox's OK (major or runtime bumps)"
    return out(DEPS, "ask", why, prs=ask)


def dependabot(c: Lanes) -> Entry | None:
    taken = deps_items(c, "dependabot")
    prs = [p for p in c.prs if (auto_lands(p["head"]) or approved(c, p)) and p["item"] not in taken]
    if not prs:
        return None
    pr = prs[0]
    return out(
        DEPS,
        "dependabot",
        f"round-robin: its turn, the oldest Dependabot PR it may land (#{pr['pr']})",
        item=pr["item"],
        pr=pr["pr"],
        title=pr["title"],
        head=pr["head"],
        head_oid=pr["head_oid"],
        url=pr["url"],
        worktree=f".claude/worktrees/{DEPS}",
        branch=f"lane/{DEPS}",
    )


def new_work(c: Lanes) -> Entry | None:
    candidates = []
    for lane in c.open:
        if lane in c.running:
            continue
        if lane == DEPS:
            if decision := dependabot(c):
                candidates.append((last_cycle_ts(c.ledger[lane]), c.lanes.index(lane), decision))
            continue
        taken = {line.get("item") for line in c.ledger[lane] if line.get("action") == "new"}
        items = [i for i in c.queues.get(lane) or [] if i not in taken]
        if lane not in ALWAYS_WORK and not items:
            continue
        if lane in SELF_PICK and not items and backed_off(c.ledger[lane], c.now):
            continue
        if metric_flat(c.ledger[lane]):
            why = f"its metric didn't rise in the last {FLAT_CYCLES} cycles, so it goes to Maddox"
            return out(lane, "pause", why)
        if items and lane == "access" and items[0].startswith(DIRECT):
            decision = out(lane, "new", "round-robin: its turn", item=items[0], direct=True)
        elif items or lane not in SELF_PICK:
            extra = {"persona": c.persona} if lane == "access" and c.persona else {}
            item = items[0] if items else None
            decision = out(lane, "new", "round-robin: its turn", item=item, **extra)
        else:
            before = [line["item"] for line in self_picks(c.ledger[lane]) if line.get("item")]
            why = "round-robin: its turn, self-pick"
            decision = out(lane, "new", why, item=None, pick=True, picked_before=before)
        candidates.append((last_cycle_ts(c.ledger[lane]), c.lanes.index(lane), decision))
    if not candidates:
        return None
    return min(candidates, key=lambda x: (x[0], x[1]))[2]


def nothing(c: Lanes) -> Entry:
    if c.running:
        names = ", ".join(c.running)
        return out(next(iter(c.running)), "wait", f"{names} landing; no other lane has work")
    held = f" ({', '.join(sorted(c.held))} paused)" if c.held else ""
    return out(None, "idle", f"no lane has work{held}")


RULES = (
    main_red,
    failed_land,
    interrupted_land,
    unlanded,
    recheck,
    flake,
    deps_close,
    deps_ask,
    new_work,
)


# gh's PRs as the deps lane uses them, oldest first; anything malformed is left out.
def dependabot_prs(raw: Any) -> list[Entry]:
    prs = []
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict):
            continue
        n, head, oid = p.get("number"), p.get("headRefName"), p.get("headRefOid")
        if not (isinstance(n, int) and isinstance(head, str) and isinstance(oid, str) and oid):
            continue
        prs.append(
            {
                "pr": n,
                "title": str(p.get("title") or ""),
                "head": head,
                "head_oid": oid,
                "url": str(p.get("url") or ""),
                "created": str(p.get("createdAt") or ""),
                "item": f"#{n}@{oid[:12]}",
            }
        )
    return sorted(prs, key=lambda p: (p["created"], p["pr"]))


def decide(
    status: Entry,
    ledgers: dict[str, list[Entry]],
    queues: dict[str, list[str]],
    prs: Any = None,
    now: datetime | None = None,
    *,
    persona: str | None = None,
) -> Entry:
    def by_lane(section: str) -> dict[str, Entry]:
        found: dict[str, Entry] = {}
        for entry in status.get(section) or []:
            if (lane := lane_of(entry.get("branch"))) and lane not in found:
                found[lane] = entry
        return found

    lanes = [*LANES, *sorted(set(ledgers) - set(LANES))]
    ledger = {lane: ledgers.get(lane, []) for lane in lanes}
    sections = {s: by_lane(s) for s in ("failures", "interrupted", "running", "not_landed")}
    for section in sections.values():
        for lane in set(section) - set(lanes):
            del section[lane]
    for lane in lanes:
        line = last_land(ledger[lane])
        if lane not in sections["running"] and line and land_alive(line.get("land_pid")):
            sections["running"][lane] = {"branch": f"lane/{lane}", "pid": line["land_pid"]}
    # What land-status says about a lane still landing is from before this land.
    for name in ("failures", "interrupted", "not_landed"):
        for lane in set(sections[name]) & set(sections["running"]):
            del sections[name][lane]
    held = {lane for lane in lanes if paused(ledger[lane])}
    c = Lanes(
        status, lanes, ledger, queues, held, **sections, prs=dependabot_prs(prs), persona=persona
    )
    if now is not None:
        c.now = now
    for rule in RULES:
        if (decision := rule(c)) is not None:
            return decision
    return nothing(c)


def load_status(path: str | None) -> Entry:
    if path:
        text = sys.stdin.read() if path == "-" else Path(path).read_text()
    else:
        # land-status exits 1 when anything needs looking at; its JSON is what counts.
        r = subprocess.run(
            [str(HERE / "land-status.sh"), "--json"], check=False, capture_output=True, text=True
        )
        text = r.stdout
    status = json.loads(text)
    if not isinstance(status, dict) or "main" not in status:
        raise ValueError("not land-status --json output")
    return status


GH_PRS = [
    "gh", "pr", "list", "--author", "app/dependabot", "--state", "open",
    "--json", "number,title,headRefName,headRefOid,createdAt,url", "--limit", "50",
]  # fmt: skip


# No PR list is no deps work, not a stop: the other lanes go on.
def load_prs(path: str | None) -> Any:
    try:
        if path:
            text = sys.stdin.read() if path == "-" else Path(path).read_text()
        else:
            r = subprocess.run(
                GH_PRS, cwd=HERE.parent, check=True, capture_output=True, text=True, timeout=60
            )
            text = r.stdout
        prs = json.loads(text)
        if not isinstance(prs, list):
            raise ValueError("not a list")
        return prs
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        print(f"lane-next: no Dependabot PRs, couldn't list them: {e}", file=sys.stderr)
        return []


def main(argv: list[str]) -> int:
    status_path, lanes_dir, prs_path, now = None, HERE.parent / ".notes" / "lanes", None, None
    persona = None
    args = iter(argv)
    for arg in args:
        if arg == "--status":
            status_path = next(args, None)
        elif arg == "--lanes":
            lanes_dir = Path(next(args, ""))
        elif arg == "--prs":
            prs_path = next(args, None)
        elif arg == "--now" and (now := parse_ts(next(args, ""))):
            continue
        elif arg == "--persona" and next(args, None) == "quinn":
            persona = "quinn"
        else:
            print(
                "usage: scripts/lane-next.py [--status FILE] [--lanes DIR] [--prs FILE] "
                "[--now ISO] [--persona quinn]",
                file=sys.stderr,
            )
            return 2
    try:
        status = load_status(status_path)
    except (OSError, ValueError) as e:
        print(f"lane-next: can't read land status: {e}", file=sys.stderr)
        return 1
    ledgers = {p.stem: read_ledger(p) for p in sorted(lanes_dir.glob("*.jsonl"))}
    queues = {
        p.name.removesuffix("-queue.md"): queue_items(p)
        for p in sorted(lanes_dir.glob("*-queue.md"))
    }
    decision = decide(status, ledgers, queues, load_prs(prs_path), now, persona=persona)
    print(json.dumps(decision, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
