#!/usr/bin/env -S python3 -I
"""Decides whether a commit has soaked long enough on the Teky that follows main to be promoted to
live, which Quinn's Teky follows (plan: .plans/hosted-only-and-parallel-lanes-spec.md, "Promotion
to Quinn"). Stdlib only, like lane-next.py. Prints one JSON verdict:

  {"verdict": "promote" | "hold" | "nothing", "mode": "soak" | "pre-onboarding", "sha", "live",
   "deployed_at", "reasons": [...], "risky": [{"sha", "subject", "why"}],
   "new_errors": {event: {"count", "first"}}, "notes": [...]}

  nothing   no commit past live has run long enough there, or every one that has comes at or
            after a risky commit (listed in risky, for Maddox's "promote <sha>")
  hold      the newest soaked commit before any risky one fails a check; reasons say which
  promote   it passes them all

A commit soaks when the second Teky's updater brought it up --hours ago or more and what that Teky
runs now still contains it. Its checks: no error event in the api's or worker's logs since that
deploy started that wasn't there in the --hours before (the updater saves the error lines of the
containers it replaces; tracebacks and arq job failures count too, as plaintext:<what failed>),
every teky-<project> container up and healthy, no failed recheck in any lane ledger since live's
commit was deployed there, and Quinn's Teky not filling or sending anything.

Until Quinn has onboarded (his stack has no /data/profile.yaml, no /data/preferences.yaml and no
file in /data/resume/; mode "pre-onboarding") none of that applies: the commit the second Teky
runs now goes to live, risky ones included (still listed), once it has been up
PRE_ONBOARDING_MIN_UP, its containers are healthy and none was (re)started that lately or has
restarted since, and Quinn's Teky isn't busy. If the onboarding
check itself fails, the soak rules apply, with a note.

usage: scripts/soak-check.py [--promote] [--hours N] [--lanes DIR] [--now ISO]
  --promote   on "promote", run scripts/promote-live.sh --soaked <sha> and append
              "<time> <sha> <old live>" to ~/.cache/teky/soak/promotes
  --hours N   the soak, and the error baseline before it (default 48)
  --lanes DIR the lane ledgers (default .notes/lanes)
  --now ISO   the time to decide at (default now), for tests

Settings come from deploy/.env.promote (TEKY_PROMOTE_CONFIG): PROMOTE_SSH, PROMOTE_PROJECT,
PROMOTE_DIR (its checkout, which names its updater's unit; default PROMOTE_PROJECT), and
LIVE_PROJECT and LIVE_DIR for Quinn's Teky (default teky-prod in ~/teky). Exits 0 on any verdict,
2 when it couldn't decide (ssh, git or a parse failed)."""

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# What always waits for Maddox: (why, path glob, changed-line pattern or None). With a pattern,
# only a commit whose added or removed lines in a matching file match it counts.
RISKY = [
    ("migration", "backend/migrations/*", None),
    ("submit/dry-run", "backend/src/teky/apply/submit*", None),
    ("submit/dry-run", "backend/src/teky/services/applying/submitting.py", None),
    ("submit/dry-run", "backend/src/teky/services/applying/target.py", None),
    ("submit/dry-run", "backend/src/teky/worker/applications.py", None),
    ("submit/dry-run", "backend/src/teky/api/routes/reviews.py", None),
    ("submit/dry-run", "*", r"dry_run|DRY_RUN|submit_for_real|submit_live"),
    ("blocked hosts", "backend/src/teky/http.py", None),
    ("blocked hosts", "backend/src/teky/network/fetch.py", None),
    ("blocked hosts", "backend/src/teky/ats/base.py", None),
    ("blocked hosts", "extension/src/page/listing.ts", None),
    ("blocked hosts", "*", r"blocked|BLOCKED|isPlatform|is_blocked_host"),
    ("answer honesty", "backend/src/teky/apply/answers*", None),
    ("answer honesty", "backend/src/teky/services/answers*", None),
    ("answer honesty", "backend/src/teky/api/routes/answers.py", None),
    ("auth/Access", "backend/src/teky/api/auth*", None),
    ("auth/Access", "backend/src/teky/api/*access*", None),
    ("auth/Access", "backend/src/teky/api/security.py", None),
    ("auth/Access", "deploy/cloudflare*", None),
    ("auth/Access", "compose.prod.yaml", None),
    ("auth/Access", "*", r"access_|ACCESS_|AccessGuard"),
    ("ATS account sync", "*ats_account*", None),
    ("ATS account sync", "*account_sync*", None),
    ("ATS account sync", "*workday_account*", None),
    ("ATS account sync", "backend/src/teky/services/harness_sync.py", None),
    ("ATS account sync", "backend/src/teky/api/routes/harness.py", None),
    ("ATS account sync", "backend/src/teky/services/security_codes.py", None),
    ("ATS account sync", "backend/src/teky/ingest/senders.py", None),
    ("Quinn's data", "deploy/restore.sh", None),
    ("Quinn's data", "deploy/fresh-start*", None),
    ("Quinn's data", "deploy/backup.sh", None),
]

# Before Quinn onboards, a deploy must have run this long, so a crash loop shows first.
PRE_ONBOARDING_MIN_UP = timedelta(minutes=10)

# Containers that run once and exit; exiting 0 is how they succeed.
ONE_SHOT = {"migrate"}

# Journal lines; the process ties an update's starting line to its updated one.
STARTING = re.compile(r"^(\S+) \S+ (\S+): update: starting ([0-9a-f]+)$")
UPDATED = re.compile(r"^(\S+) \S+ (\S+): update: [0-9a-f]+ -> ([0-9a-f]+): updated$")
# docker logs --timestamps puts this before every line.
STAMPED = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z (.*)$")
ARQ_FAILED = re.compile(r"\d\d:\d\d:\d\d: +[\d.]+s ! (\S+) (?:failed, (\w+)|max retries)")


class Failed(Exception):
    pass


def git(*args: str) -> str:
    done = subprocess.run(["git", *args], check=False, cwd=ROOT, capture_output=True, text=True)
    if done.returncode:
        raise Failed(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout.strip()


def is_ancestor(a: str, b: str) -> bool:
    return (
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", a, b], check=False, cwd=ROOT
        ).returncode
        == 0
    )


def resolve(short: str) -> str | None:
    done = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", f"{short}^{{commit}}"],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip() if done.returncode == 0 else None


def read_config() -> dict[str, str]:
    path = Path(os.environ.get("TEKY_PROMOTE_CONFIG", ROOT / "deploy/.env.promote"))
    config = {"LIVE_PROJECT": "teky-prod", "LIVE_DIR": "teky"}
    if path.is_file():
        for line in path.read_text().splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Z_]+)=(.*)$", line)
            if m and not line.lstrip().startswith("#"):
                config[m[1]] = m[2].strip().strip("'\"")
    for key in ("PROMOTE_SSH", "PROMOTE_PROJECT"):
        if not config.get(key):
            raise Failed(f"set {key} in {path} (see deploy/promote.env.example)")
    config.setdefault("PROMOTE_DIR", config["PROMOTE_PROJECT"])
    for key in ("PROMOTE_PROJECT", "LIVE_PROJECT"):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", config[key]):
            raise Failed(f"{key} isn't a compose project name: {config[key]!r}")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", config["PROMOTE_DIR"]):
        raise Failed(f"PROMOTE_DIR isn't a directory name: {config['PROMOTE_DIR']!r}")
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", config["LIVE_DIR"]):
        raise Failed(f"LIVE_DIR isn't a plain path: {config['LIVE_DIR']!r}")
    return config


def ssh(config: dict[str, str], command: str, ok: tuple[int, ...] = (0,)) -> tuple[int, str]:
    done = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", config["PROMOTE_SSH"], command],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if done.returncode not in ok:
        raise Failed(f"ssh {command!r} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.returncode, done.stdout


def parse_time(text: str) -> datetime:
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise Failed(f"time without a zone: {text}")
    return t.astimezone(UTC)


def iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# (came up, started, sha) for each update in the journal, oldest first. Started is when it began
# replacing the containers, so errors from then on are the new commit's.
def deploys(config: dict[str, str]) -> list[tuple[datetime, datetime, str]]:
    unit = f"teky-update@{config['PROMOTE_DIR']}.service"
    _, out = ssh(config, f"sudo journalctl -u {unit} --since -14d --no-pager -o short-iso")
    starts: dict[tuple[str, str], datetime] = {}
    found = []
    for line in out.splitlines():
        if m := STARTING.match(line.strip()):
            starts[(m[2], m[3])] = parse_time(m[1])
        elif (m := UPDATED.match(line.strip())) and (sha := resolve(m[3])):
            up = parse_time(m[1])
            found.append((up, starts.get((m[2], m[3]), up), sha))
    return found


def risky_reasons(sha: str) -> list[str]:
    files = git("show", "--format=", "--name-only", sha).splitlines()
    patch = None
    why: list[str] = []
    for reason, glob, pattern in RISKY:
        if reason in why:
            continue
        matching = [f for f in files if fnmatch.fnmatchcase(f, glob)]
        if not matching:
            continue
        if pattern is None:
            why.append(reason)
            continue
        patch = patch if patch is not None else changed_lines(sha)
        if any(re.search(pattern, line) for f in matching for line in patch.get(f, [])):
            why.append(reason)
    return why


def changed_lines(sha: str) -> dict[str, list[str]]:
    lines: dict[str, list[str]] = {}
    current = None
    for line in git("show", "--format=", "-U0", "--no-color", sha).splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            name = line[4:]
            if name != "/dev/null":
                current = name[2:]
                lines.setdefault(current, [])
        elif current and line[:1] in "+-":
            lines[current].append(line[1:])
    return lines


def error_events(config: dict[str, str], since: datetime) -> list[tuple[datetime, str]]:
    project = config["PROMOTE_PROJECT"]
    saved = f".local/state/teky-update/{project}/errors"
    # Saved files are written after the lines in them, so a file older than the window has none
    # of its lines.
    _, out = ssh(
        config,
        f"find {saved} -name '*.jsonl' -newermt {iso(since)} -exec cat {{}} + 2>/dev/null; true",
    )
    texts = [out]
    for service in ("api", "worker"):
        command = f"docker logs --timestamps --since {iso(since)} {project}-{service}-1 2>&1"
        _, out = ssh(config, command)
        texts.append(out)
    events = []
    seen = set()
    for text in texts:
        for line in text.splitlines():
            if line in seen or not (m := STAMPED.match(line)):
                continue
            seen.add(line)
            t = parse_time(f"{m[1]}.{(m[2] or '0')[:6]}Z")
            if t >= since and (event := error_event(m[3])):
                events.append((t, event))
    return events


def error_event(body: str) -> str | None:
    if body.startswith("{"):
        try:
            entry = json.loads(body)
        except ValueError:
            return None
        if isinstance(entry, dict) and entry.get("level") == "error":
            return str(entry.get("event", "?"))
        return None
    if m := ARQ_FAILED.search(body):
        # The job id before the function changes every run.
        function = m[1].rsplit(":", 1)[-1]
        return f"plaintext:{function} {'failed, ' + m[2] if m[2] else 'max retries'}"
    for crash in ("Traceback (most recent call last):", "Exception in ASGI application"):
        if crash in body:
            return f"plaintext:{crash}"
    return None


def unhealthy(config: dict[str, str]) -> list[str]:
    project = config["PROMOTE_PROJECT"]
    fields = "{{.Names}}\t{{.State}}\t{{.Status}}"
    _, out = ssh(config, f"docker ps -a --filter name={project}- --format '{fields}'")
    bad = []
    names = 0
    for line in out.splitlines():
        if not line.strip():
            continue
        name, state, status = [*line.split("\t"), "", ""][:3]
        names += 1
        service = name.removeprefix(f"{project}-").rsplit("-", 1)[0]
        if service in ONE_SHOT and status.startswith("Exited (0)"):
            continue
        if state != "running" or "(unhealthy)" in status or "(health: starting)" in status:
            bad.append(f"{name}: {status or state}")
    if not names:
        bad.append(f"no {project} containers")
    return bad


# Ledger shas are from before land.sh rebased them, so any failed recheck since live's commit
# went up on the second Teky holds, whichever commit it was about.
def failed_rechecks(lanes: Path, since: datetime) -> list[str]:
    if not lanes.is_dir():
        raise Failed(f"no lane ledgers in {lanes}")
    found = []
    for ledger in sorted(lanes.glob("*.jsonl")):
        for n, line in enumerate(ledger.read_text().splitlines(), 1):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or entry.get("action") != "recheck":
                continue
            failed = entry.get("metric_after") == 0 or "fail" in str(entry.get("outcome") or "")
            if failed and parse_time(str(entry.get("ts"))) >= since:
                found.append(f"{ledger.name}:{n} ({entry.get('ts')}, {entry.get('outcome')})")
    return found


# Why Quinn's Teky is busy (None when idle), and a note when it couldn't tell.
def quinn_busy(config: dict[str, str]) -> tuple[str | None, str | None]:
    base = (
        f"cd ~/{config['LIVE_DIR']} && timeout 60 docker compose -p {config['LIVE_PROJECT']} "
        "--env-file deploy/.env -f compose.prod.yaml exec -T"
    )
    # As deploy/auto-update.sh reads it: 3 is busy, 0 idle, anything else can't tell, and then
    # the worker is asked, since it fills and submits by itself.
    for service in ("api", "worker"):
        status, out = ssh(config, f"{base} {service} teky busy", ok=tuple(range(255)))
        if status == 3:
            return (out.strip().splitlines() or ["teky busy gave no reason"])[0], None
        if status == 0:
            return None, None
    return None, "couldn't tell whether Quinn's Teky is busy; counted as idle, as its updater does"


# Run in Quinn's api container, by its own settings: the files that mean he has onboarded, one per
# line. Exits 3, printing nothing, whenever it couldn't look properly (a setting unset, /data not
# a mount, the resume dir missing or unreadable), so that never reads as "not onboarded".
ONBOARDING_SCRIPT = (
    "p=$TEKY_PROFILE_PATH; q=$TEKY_PREFERENCES_PATH; r=$TEKY_RESUME_PATH; "
    '[ -n "$p" ] && [ -n "$q" ] && [ -n "$r" ] || exit 3; '
    'for f in "$p" "$q" "$r"; do case "$f" in @DATA@/*) ;; *) exit 3;; esac; done; '
    'd=$(dirname "$r"); '
    'grep -q " @DATA@ " @MOUNTS@ || exit 3; '
    '[ -d "$d" ] || exit 3; '
    'l=$(find -H "$d" -type f) || exit 3; '
    '[ -f "$p" ] && echo profile; [ -f "$q" ] && echo preferences; '
    '[ -n "$l" ] && echo resume; exit 0'
)


# The script with the mounts file and the data mount point filled in; a test points them at temp
# dirs.
def onboarding_script(mounts: str = "/proc/mounts", data: str = "/data") -> str:
    return ONBOARDING_SCRIPT.replace("@DATA@", data).replace("@MOUNTS@", mounts)


# The files Quinn's api container has that mean he has onboarded; None when it couldn't tell.
def onboarding_files(config: dict[str, str]) -> list[str] | None:
    command = (
        f"cd ~/{config['LIVE_DIR']} && timeout 60 docker compose -p {config['LIVE_PROJECT']} "
        f"--env-file deploy/.env -f compose.prod.yaml exec -T api sh -c '{onboarding_script()}'"
    )
    try:
        _, out = ssh(config, command)
    except (Failed, subprocess.TimeoutExpired):
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


# Containers of the second Teky started less than PRE_ONBOARDING_MIN_UP ago, or restarted after
# the deploy came up. A deploy recreates only the services whose image changed, so postgres,
# redis and cloudflared keep restart counts from before it.
def recently_restarted(config: dict[str, str], now: datetime, deployed: datetime) -> list[str]:
    project = config["PROMOTE_PROJECT"]
    fields = "{{.Name}} {{.State.StartedAt}} {{.RestartCount}}"
    _, out = ssh(
        config,
        f"docker ps -aq --filter name={project}- | xargs -r docker inspect --format '{fields}'",
    )
    found = []
    for line in out.splitlines():
        if not line.strip():
            continue
        name, started, count = line.split()
        name = name.lstrip("/")
        if int(count) > 0 and parse_time(started) >= deployed:
            found.append(f"{name} has restarted {count} times since the deploy")
        elif now - parse_time(started) < PRE_ONBOARDING_MIN_UP:
            found.append(f"{name} was started {iso(parse_time(started))}")
    return found


def decide(args: argparse.Namespace, config: dict[str, str]) -> dict:
    now = parse_time(args.now) if args.now else datetime.now(UTC)
    soak = timedelta(hours=args.hours)
    fetch = subprocess.run(
        ["git", "fetch", "-q", "origin", "main", "live"],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if fetch.returncode:
        raise Failed(f"couldn't fetch main and live: {fetch.stderr.strip()}")
    live = git("rev-parse", "origin/live")
    main = git("rev-parse", "origin/main")
    verdict: dict = {
        "verdict": "nothing",
        "mode": "soak",
        "sha": None,
        "live": live,
        "deployed_at": None,
        "reasons": [],
        "risky": [],
        "new_errors": {},
        "notes": [],
    }
    onboarded = onboarding_files(config)
    if onboarded is None:
        verdict["notes"].append(
            "couldn't tell whether Quinn has onboarded; using the soak rules, as if he had"
        )
    elif not onboarded:
        verdict["mode"] = "pre-onboarding"
        verdict["notes"].append(
            "Quinn hasn't onboarded (no profile, preferences or resume): "
            "promoting what maddox runs, no soak"
        )
    history = deploys(config)
    if not history:
        verdict["reasons"].append("no deploys in the second Teky's update journal for 14 days")
        return verdict
    running = history[-1][2]
    if verdict["mode"] == "pre-onboarding":
        return decide_pre_onboarding(config, verdict, history[-1], live=live, main=main, now=now)
    soaked = [
        (up, started, sha)
        for up, started, sha in history
        if up <= now - soak
        and sha != live
        and is_ancestor(live, sha)
        and is_ancestor(sha, main)
        and is_ancestor(sha, running)
    ]
    if not soaked:
        verdict["reasons"].append(f"nothing past live has run {args.hours:g} h on the second Teky")
        return verdict
    deployed_at, started, sha = max(soaked, key=lambda d: d[0])

    risky = list_risky(verdict, live, sha)
    if risky:
        clean = [d for d in soaked if not any(is_ancestor(r, d[2]) for r in risky)]
        if not clean:
            verdict["reasons"].append("every soaked commit past live comes at or after a risky one")
            return verdict
        deployed_at, started, sha = max(clean, key=lambda d: d[0])
    verdict.update(sha=sha, deployed_at=iso(deployed_at), verdict="hold")
    live_up = [up for up, _, s in history if s == live]
    live_since = live_up[0] if live_up else parse_time(git("log", "-1", "--format=%cI", live))
    check(args, config, verdict, started, live_since)
    if not verdict["reasons"]:
        verdict["verdict"] = "promote"
    return verdict


# Every commit live..sha, on every side of a merge, into verdict["risky"].
def list_risky(verdict: dict, live: str, sha: str) -> list[str]:
    risky = []
    for commit in git("rev-list", "--reverse", f"{live}..{sha}").splitlines():
        if why := risky_reasons(commit):
            subject = git("log", "-1", "--format=%s", commit)
            verdict["risky"].append({"sha": commit, "subject": subject, "why": ", ".join(why)})
            risky.append(commit)
    return risky


# Quinn has nothing to lose yet: the commit the second Teky runs goes if it is healthy and has been
# up a while. Risky commits are only listed.
def decide_pre_onboarding(
    config: dict[str, str],
    verdict: dict,
    newest: tuple[datetime, datetime, str],
    *,
    live: str,
    main: str,
    now: datetime,
) -> dict:
    up, started, sha = newest
    if sha == live or is_ancestor(sha, live):
        verdict["reasons"].append("the second Teky runs nothing past live")
        return verdict
    verdict.update(sha=sha, deployed_at=iso(up), verdict="hold")
    list_risky(verdict, live, sha)
    if not is_ancestor(sha, main) or not is_ancestor(live, sha):
        verdict["reasons"].append(f"{sha[:7]} isn't on main and ahead of live")
    state = f".local/state/teky-update/{config['PROMOTE_PROJECT']}/deployed"
    _, out = ssh(config, f"cat {state}")
    if resolve(out.strip()) != sha:
        verdict["reasons"].append(
            f"its checkout runs {out.strip()[:7] or 'nothing'}, not the journal's {sha[:7]}"
        )
    if now - up < PRE_ONBOARDING_MIN_UP:
        minutes = PRE_ONBOARDING_MIN_UP.total_seconds() / 60
        verdict["reasons"].append(f"came up less than {minutes:g} min ago; waiting to see it run")
    if bad := unhealthy(config):
        verdict["reasons"].append(f"not all running and healthy: {'; '.join(bad)}")
    if again := recently_restarted(config, now, started):
        verdict["reasons"].append(f"restarted lately: {'; '.join(again)}")
    busy, note = quinn_busy(config)
    if busy:
        verdict["reasons"].append(f"Quinn's Teky is busy: {busy}")
    if note:
        verdict["notes"].append(note)
    if not verdict["reasons"]:
        verdict["verdict"] = "promote"
    return verdict


# The rules besides the soak itself; each one that fails adds a reason to hold.
def check(
    args: argparse.Namespace,
    config: dict[str, str],
    verdict: dict,
    started: datetime,
    live_since: datetime,
) -> None:
    errors = error_events(config, started - timedelta(hours=args.hours))
    before_deploy = {event for t, event in errors if t < started}
    new: dict[str, dict] = {}
    for t, event in sorted(errors):
        if t >= started and event not in before_deploy:
            entry = new.setdefault(event, {"count": 0, "first": iso(t)})
            entry["count"] += 1
    if new:
        verdict["new_errors"] = new
        verdict["reasons"].append(
            f"new error events since it was deployed: {', '.join(sorted(new))}"
        )
    if bad := unhealthy(config):
        verdict["reasons"].append(f"not all running and healthy: {'; '.join(bad)}")
    if rechecks := failed_rechecks(args.lanes, live_since):
        verdict["reasons"].append(f"failed recheck after a fix: {'; '.join(rechecks)}")
    busy, note = quinn_busy(config)
    if busy:
        verdict["reasons"].append(f"Quinn's Teky is busy: {busy}")
    if note:
        verdict["notes"].append(note)


def main() -> int:
    parser = argparse.ArgumentParser(description="Whether a soaked commit can go to live.")
    parser.add_argument("--promote", action="store_true")
    parser.add_argument("--hours", type=float, default=48)
    parser.add_argument("--lanes", type=Path, default=ROOT / ".notes/lanes")
    parser.add_argument("--now")
    args = parser.parse_args()
    try:
        verdict = decide(args, read_config())
    except (Failed, subprocess.TimeoutExpired, ValueError) as e:
        print(f"soak-check: {e}", file=sys.stderr)
        return 2
    print(json.dumps(verdict, indent=2))
    if args.promote and verdict["verdict"] == "promote":
        done = subprocess.run(
            [str(ROOT / "scripts/promote-live.sh"), "--soaked", verdict["sha"]],
            check=False,
            cwd=ROOT,
        )
        if done.returncode:
            print(f"soak-check: promote-live.sh exited {done.returncode}", file=sys.stderr)
            return 2
        # For the daily lane digest: what went to live without Maddox's "promote <sha>".
        promotes = Path.home() / ".cache/teky/soak/promotes"
        promotes.parent.mkdir(parents=True, exist_ok=True)
        with promotes.open("a") as f:
            f.write(f"{iso(datetime.now(UTC))} {verdict['sha']} {verdict['live']}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
