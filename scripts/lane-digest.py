#!/usr/bin/env -S python3 -I
"""Writes the lane loop's daily digest: one UTC day of lane cycles, lands, flakes, decisions,
parked items, the soak verdict and the backup pull, as short markdown. Stdlib only, like
lane-next.py. The first line is the headline the lanes skill sends as a PushNotification:

  Lanes <date>: N landed, M failed, K parked, T tokens

usage: scripts/lane-digest.py [--date YYYY-MM-DD] [--lanes DIR] [--land DIR] [--write [--force]]
                              [--email]
  --date      the UTC day (default: the newest of the last 3 finished days without a digest
              file, else yesterday)
  --lanes     the lane ledgers (default .notes/lanes); decisions.md and parked.md are read from
              the refine dir next to it
  --land      land.sh's ledger (default ~/.cache/teky/land)
  --write     also save it as <lanes>/digest-<date>.md, unless that exists and --force isn't given
  --email     send it to maddox.teky.example.com's own user through `teky send-note` over ssh (settings
              from deploy/.env.promote or TEKY_PROMOTE_CONFIG, as soak-check.py reads them);
              skipped when the day's digest file exists, unless --force
  --now ISO   the time to pick the default day at, for tests

The backup pull is read from BACKUP_SSH's ~/Library/Logs/teky-backup-pull.log (same config).

A source it can't read becomes a "couldn't read" line. Exits 1 only when --email fails."""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SHORT = 7


def parse_time(text: object) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t.astimezone(UTC) if t.tzinfo else None


def on_day(text: object, day: date) -> bool:
    t = parse_time(text)
    return t is not None and t.date() == day


def tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    return f"{n / 1000:.0f}k" if n >= 1000 else str(n)


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=False, capture_output=True, text=True, **kwargs)


def stderr_of(done: subprocess.CompletedProcess | None) -> str:
    text = " ".join((done.stderr or "").split()) if done else ""
    return f": {text[-200:]}" if text else ""


def count(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# Per lane: what its cycles did that day. Returns the lines and the tokens they used.
def lanes_section(lanes: Path, day: date, out: list[str]) -> int:
    total = 0
    ledgers = sorted(lanes.glob("*.jsonl")) if lanes.is_dir() else []
    if not ledgers:
        out.append(f"- couldn't read the lane ledgers in {lanes}")
        return 0
    for ledger in ledgers:
        try:
            lines = ledger.read_text().splitlines()
        except OSError as e:
            out.append(f"- couldn't read {ledger.name}: {e.strerror}")
            continue
        cycles: Counter[str] = Counter()
        lands, moves = [], []
        spent = agents = 0
        for line in lines:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict) or not on_day(entry.get("ts"), day):
                continue
            action = str(entry.get("action"))
            cycles[f"{action} {entry['outcome']}" if entry.get("outcome") else action] += 1
            if entry.get("land") == "started" or entry.get("outcome") == "land_started":
                lands.append(str(entry.get("sha") or "?")[:SHORT])
            if "metric_after" in entry:
                moves.append(f"{entry.get('metric_before')} -> {entry.get('metric_after')}")
            spent += count(entry.get("tokens"))
            agents += count(entry.get("agents"))
        if not cycles:
            continue
        total += spent
        parts = [", ".join(f"{what} {n}" for what, n in sorted(cycles.items()))]
        if lands:
            parts.append(f"lands started {' '.join(lands)}")
        if moves:
            parts.append(f"metric {', '.join(moves)}")
        parts.append(f"{tokens(spent)} tokens / {agents} agents")
        out.append(f"- **{ledger.stem}:** {'; '.join(parts)}")
    return total


def branch_entries(land: Path) -> dict[str, dict]:
    entries = {}
    for path in land.glob("*.json"):
        try:
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("branch"):
            entries[entry["branch"]] = entry
    return entries


# Why a failed land failed, from its branch's entry when that still remembers the sha.
def why_failed(entry: dict | None, sha: str) -> str:
    if not entry:
        return ""
    if entry.get("sha") == sha:
        labels = [f"{a.get('test')}: {a.get('label')}" for a in entry.get("attribution") or []]
        return (
            "; ".join(labels)
            or ", ".join(entry.get("failed_tests") or [])
            or entry.get("reason")
            or ""
        )
    previous = entry.get("previous") or {}
    if previous.get("sha") == sha:
        return ", ".join(previous.get("failed_tests") or []) or previous.get("reason") or ""
    return ""


def land_section(land: Path, day: date, out: list[str]) -> tuple[int, int]:
    try:
        events = (land / "events").read_text().splitlines()
    except OSError:
        out.append(f"- couldn't read {land / 'events'}")
        return 0, 0
    entries = branch_entries(land)
    landed, failed = [], []
    for line in events:
        fields = line.split()
        if len(fields) < 5 or not on_day(fields[1], day):
            continue
        _, _, branch, state, sha = fields[:5]
        name = branch.removeprefix("lane/")
        if state == "landed":
            landed.append(f"{sha[:SHORT]} ({name})")
        elif state == "failed":
            why = why_failed(entries.get(branch), sha)
            failed.append(f"{sha[:SHORT]} ({name}){': ' + why if why else ''}")
    out.append(f"- **Landed ({len(landed)}):** {', '.join(landed) or 'none'}")
    out.append(f"- **Failed lands ({len(failed)}):** {'; '.join(failed) or 'none'}")
    reruns = [
        f"{str(e.get('sha'))[:SHORT]} ({b.removeprefix('lane/')}, {e.get('state')})"
        for b, e in sorted(entries.items())
        if e.get("rerun") and on_day(e.get("finished"), day)
    ]
    if reruns:
        out.append(f"- **CI reruns:** {', '.join(reruns)}")
    try:
        flakes = [
            line.split(maxsplit=3)
            for line in (land / "flakes").read_text().splitlines()
            if on_day(line.split(maxsplit=1)[0] if line.strip() else "", day)
        ]
        found = [f"{f[3]} ({f[1].removeprefix('lane/')})" for f in flakes if len(f) == 4]
        out.append(f"- **Flakes:** {'; '.join(found) or 'none'}")
    except OSError:
        out.append(f"- couldn't read {land / 'flakes'}")
    return len(landed), len(failed)


def status_section(land: Path, out: list[str]) -> None:
    env = {**os.environ, "TEKY_LAND_DIR": str(land)}
    done = None
    try:
        done = run([str(ROOT / "scripts/land-status.sh"), "--json"], env=env, timeout=120)
        status = json.loads(done.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        why = stderr_of(done) or f": {e}"[:202]
        out.append(f"- couldn't read scripts/land-status.sh --json{why}")
        return
    running = [
        f"{str(e.get('sha'))[:SHORT]} ({str(e.get('branch')).removeprefix('lane/')})"
        for e in status.get("running") or []
    ]
    failing = [
        f"{str(e.get('sha'))[:SHORT]} ({str(e.get('branch')).removeprefix('lane/')}): "
        f"{e.get('reason') or ', '.join(e.get('failed_tests') or []) or '?'}"
        for e in status.get("failures") or []
    ]
    main = (status.get("main") or {}).get("state", "?")
    out.append(
        f"- **Now:** main {main}; in flight {', '.join(running) or 'none'}; "
        f"failed {'; '.join(failing) or 'none'}"
    )


# The "## Open" entries of decisions.md and what parked.md got that day.
def refine_section(refine: Path, day: date, out: list[str]) -> int:
    try:
        text = (refine / "decisions.md").read_text()
        section = re.search(r"^## Open\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
        items = [
            line[2:].strip()[:160]
            for line in (section[1] if section else "").splitlines()
            if line.startswith("- ")
        ]
        out.append(f"- **Decisions open ({len(items)}):** {'; '.join(items) or 'none'}")
    except OSError:
        out.append(f"- couldn't read {refine / 'decisions.md'}")
    try:
        parked = [
            line[2:].strip()
            for line in (refine / "parked.md").read_text().splitlines()
            if line.startswith(f"- {day.isoformat()}")
        ]
    except OSError:
        out.append(f"- couldn't read {refine / 'parked.md'}")
        return 0
    out.append(f"- **Parked ({len(parked)}):** {'; '.join(p[:160] for p in parked) or 'none'}")
    return len(parked)


def soak_section(lanes: Path, day: date, out: list[str]) -> None:
    done = None
    try:
        done = run([str(ROOT / "scripts/soak-check.py"), "--lanes", str(lanes)], timeout=600)
        verdict = json.loads(done.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        why = stderr_of(done) or f": {e}"[:202]
        out.append(f"- couldn't read scripts/soak-check.py's verdict{why}")
    else:
        sha = str(verdict.get("sha"))[:SHORT] if verdict.get("sha") else ""
        reasons = "; ".join(verdict.get("reasons") or [])
        line = f"- **Soak (now):** {verdict.get('verdict')} {sha}".rstrip()
        out.append(line + (f" ({reasons})" if reasons else ""))
        # Before Quinn onboards, risky commits go without a soak or his OK.
        by_itself = verdict.get("mode") == "pre-onboarding"
        for r in verdict.get("risky") or []:
            goes = (
                "promotes by itself"
                if by_itself
                else f"waits for your `promote {str(r.get('sha'))[:SHORT]}`"
            )
            out.append(f"  - {goes}: {r.get('subject')} ({r.get('why')})")
    promotes = Path.home() / ".cache/teky/soak/promotes"
    try:
        lines = promotes.read_text().splitlines() if promotes.exists() else []
    except OSError:
        out.append(f"- couldn't read {promotes}")
        return
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and on_day(fields[0], day):
            out.append(f"- **Auto-promoted:** {fields[1][:SHORT]} (live was {fields[2][:SHORT]})")


# The Mac mini pulls the backups and logs each run, ending with "pull-backups: done <time>
# status=N"; a run counts on the UTC day its done line falls on.
def backup_section(day: date, out: list[str]) -> None:
    host = read_config().get("BACKUP_SSH")
    if not host:
        out.append("- couldn't read the backup pull log: set BACKUP_SSH in deploy/.env.promote")
        return
    command = "tail -n 200 ~/Library/Logs/teky-backup-pull.log"
    done = None
    try:
        done = run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command], timeout=60
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        out.append(f"- couldn't read the backup pull log: {e}"[:220])
        return
    if done.returncode:
        out.append(f"- couldn't read the backup pull log{stderr_of(done)}")
        return
    runs, current = [], []
    for line in done.stdout.splitlines():
        if not line.startswith("pull-backups:"):
            continue
        current.append(line.removeprefix("pull-backups: "))
        if m := re.match(r"pull-backups: done (\S+) status=(\d+)$", line):
            if on_day(m[1], day):
                runs.append((m[2], current))
            current = []
    if not runs:
        out.append("- **Backups:** no pull finished")
    elif all(status == "0" for status, _ in runs):
        out.append(f"- **Backups:** {len(runs)} pulls, all status=0")
    else:
        failed = [status for status, _ in runs if status != "0"]
        bad = [line for status, lines in runs if status != "0" for line in lines]
        out.append(f"- **Backups:** {len(failed)} of {len(runs)} pulls failed: {'; '.join(bad)}")


def digest(args: argparse.Namespace, day: date) -> str:
    lanes_out: list[str] = []
    spent = lanes_section(args.lanes, day, lanes_out)
    out: list[str] = []
    landed, failed = land_section(args.land, day, out)
    status_section(args.land, out)
    parked = refine_section(args.lanes.parent / "refine", day, out)
    soak_section(args.lanes, day, out)
    backup_section(day, out)
    headline = (
        f"Lanes {day.isoformat()}: {landed} landed, {failed} failed, {parked} parked, "
        f"{tokens(spent)} tokens"
    )
    return "\n".join([f"# {headline}", "", *out, "", "## Cycles (UTC)", *lanes_out]) + "\n"


def read_config() -> dict[str, str]:
    path = Path(os.environ.get("TEKY_PROMOTE_CONFIG", ROOT / "deploy/.env.promote"))
    config: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Z_]+)=(.*)$", line)
            if m and not line.lstrip().startswith("#"):
                config[m[1]] = m[2].strip().strip("'\"")
    return config


def email(text: str) -> str | None:
    config = read_config()
    if not config.get("PROMOTE_SSH") or not config.get("PROMOTE_PROJECT"):
        return "set PROMOTE_SSH and PROMOTE_PROJECT in deploy/.env.promote"
    project = config["PROMOTE_PROJECT"]
    folder = config.get("PROMOTE_DIR") or project
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project) or not re.fullmatch(
        r"[A-Za-z0-9._-]+", folder
    ):
        return "PROMOTE_PROJECT or PROMOTE_DIR isn't a plain name"
    subject = text.splitlines()[0].removeprefix("# ")
    command = (
        f"cd ~/{folder} && docker compose -p {project} --env-file deploy/.env "
        f"-f compose.prod.yaml exec -T api teky send-note --subject {shlex.quote(subject)}"
    )
    try:
        done = run(
            ["ssh", "-o", "BatchMode=yes", config["PROMOTE_SSH"], command], input=text, timeout=180
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"ssh failed: {e}"
    if done.returncode:
        return f"send-note exited {done.returncode}: {(done.stderr or done.stdout).strip()[-300:]}"
    return None


# The newest UTC day that ended before now and has no digest yet, up to 3 days back, so a late
# timer sends the day it missed; yesterday when they all have one.
def default_day(lanes: Path, now: datetime) -> date:
    yesterday = now.astimezone(UTC).date() - timedelta(days=1)
    for back in range(3):
        day = yesterday - timedelta(days=back)
        if not (lanes / f"digest-{day.isoformat()}.md").exists():
            return day
    return yesterday


def main() -> int:
    parser = argparse.ArgumentParser(description="The lane loop's daily digest.")
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--lanes", type=Path, default=ROOT / ".notes/lanes")
    parser.add_argument("--land", type=Path, default=Path.home() / ".cache/teky/land")
    parser.add_argument("--write", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--email", action="store_true")
    parser.add_argument("--now", type=parse_time)
    args = parser.parse_args()
    day = args.date or default_day(args.lanes, args.now or datetime.now(UTC))
    path = args.lanes / f"digest-{day.isoformat()}.md"
    # A written digest counts as sent, so a timer catching up never mails a day twice.
    if args.email and path.exists() and not args.force:
        print(f"lane-digest: {path} exists, so {day} went out already (--force)", file=sys.stderr)
        return 0
    text = digest(args, day)
    sys.stdout.write(text)
    if args.write:
        if path.exists() and not args.force:
            print(f"lane-digest: {path} exists; not overwritten (--force)", file=sys.stderr)
        else:
            try:
                path.write_text(text)
            except OSError as e:
                print(f"lane-digest: couldn't write {path}: {e}", file=sys.stderr)
    if args.email and (problem := email(text)):
        print(f"lane-digest: email not sent: {problem}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
