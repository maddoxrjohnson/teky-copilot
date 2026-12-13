#!/usr/bin/env -S python3 -I
"""Writes docs/numbers.md and its charts (docs/images/numbers-*.svg): counts and rates from the
merge queue's ledger, the lane loop's ledgers, git history and GitHub Actions. Stdlib only. It
reads private files (lane ledgers hold item text and reasons), so it only ever counts: no item,
reason, branch name or test id from them reaches its output.

usage: scripts/public_numbers.py [--land DIR] [--lanes DIR] [--repo DIR] [--gh-repo OWNER/NAME]
                                 [--out FILE]
"""

import argparse
import html
import json
import math
import re
import statistics
import subprocess
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

LANES = ("access", "sources", "scoring", "deps")
# Ledger lines that record the loop's own bookkeeping rather than a cycle of work.
NOT_CYCLES = {"pause", "resume"}
# Hand-recorded from the ratings-eval runs around lane C's landed scoring changes.
RATINGS_EVAL = ("0.798", "0.843", "0.914")
# Every change has gone through scripts/land.sh since this day; its ledger starts two days later.
QUEUE_START = date(2026, 11, 19)
# Lane-cycle outcomes folded into the groups the lane chart shows; anything else counts as other.
OUTCOME_GROUPS = {
    "land started": "land started",
    "rechecked": "rechecked",
    "nothing fixable": "nothing to fix",
    "recheck nothing to run": "nothing to fix",
    "decision": "needed a decision",
    "review blocked": "needed a decision",
}
GROUPS = ("land started", "rechecked", "nothing to fix", "needed a decision", "other")
TEST_DEF = re.compile(r"^\s*(?:async\s+)?def test_", re.MULTILINE)


def parse_ts(text: str) -> datetime | None:
    try:
        ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def read_lines(path: Path) -> list[str]:
    try:
        return [line for line in path.read_text().splitlines() if line.strip()]
    except OSError:
        return []


def land_numbers(land: Path) -> dict[str, Any]:
    states: Counter[str] = Counter()
    weeks: dict[date, Counter[str]] = defaultdict(Counter)
    landed_shas: set[str] = set()
    dependabot_shas: set[str] = set()
    first: datetime | None = None
    for line in read_lines(land / "events"):
        parts = line.split()
        if len(parts) < 5:
            continue
        ts, branch, state, sha = parse_ts(parts[1]), parts[2], parts[3], parts[4]
        if ts and (first is None or ts < first):
            first = ts
        states[state] += 1
        if ts and state in ("landed", "failed"):
            weeks[monday(ts.date())][state] += 1
        if state == "landed":
            landed_shas.add(sha)
            if branch == "lane/deps" or branch.startswith("dependabot"):
                dependabot_shas.add(sha)
    return {
        "since": first.date() if first else None,
        "landed": states["landed"],
        "landed_shas": len(landed_shas),
        "failed": states["failed"],
        "flakes": len(read_lines(land / "flakes")),
        "dependabot_landed": len(dependabot_shas),
        "weeks": weeks,
    }


def git_numbers(repo: Path) -> dict[str, Any]:
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "log", "origin/main", "--format=%cI"],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    dates = [d for d in (parse_ts(line.strip()) for line in out.splitlines()) if d]
    if not dates:
        return {}
    weeks = Counter(d.date().isocalendar()[:2] for d in dates)
    return {
        "commits": len(dates),
        "first": min(dates).date(),
        "last": max(dates).date(),
        "weeks": len(weeks),
        "per_week_median": statistics.median(weeks.values()),
        "per_week_max": max(weeks.values()),
        "by_monday": Counter(monday(d.date()) for d in dates),
    }


def gh_runs(gh_repo: str) -> list[dict[str, Any]] | None:
    fields = "conclusion,createdAt,updatedAt,workflowName,headBranch,headSha,event"
    try:
        out = subprocess.run(
            [
                "gh",
                "run",
                "list",
                "--repo",
                gh_repo,
                "--workflow",
                "ci.yml",
                "--limit",
                "10000",
                "--json",
                fields,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=120,
        ).stdout
        runs = json.loads(out)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return None
    return runs if isinstance(runs, list) else None


def run_kind(run: dict[str, Any], queue_passed: set[str]) -> str | None:
    """Which group a ci run counts in, or None for a run that skipped every check."""
    branch = run.get("headBranch") or ""
    if branch.startswith("queue/"):
        return "queue"
    if run.get("event") in ("schedule", "workflow_dispatch"):
        return "full"
    # ci.yml skips every step on a push to main of a sha that already passed CI, which is what
    # happens to every sha landed through the queue.
    if branch == "main" and run.get("headSha") in queue_passed:
        return None
    return "push"


def ci_numbers(runs: Iterable[dict[str, Any]]) -> dict[str, Any]:
    runs = [r for r in runs if r.get("workflowName") == "ci"]
    queue_passed = {
        r.get("headSha")
        for r in runs
        if (r.get("headBranch") or "").startswith("queue/") and r.get("conclusion") == "success"
    }
    by_month: dict[str, list[tuple[str, float]]] = defaultdict(list)
    by_kind: dict[str, list[str]] = defaultdict(list)
    weeks: dict[date, Counter[str]] = defaultdict(Counter)
    skipped = 0
    first: datetime | None = None
    for run in runs:
        start, end = parse_ts(run.get("createdAt", "")), parse_ts(run.get("updatedAt", ""))
        if not start or not end:
            continue
        first = start if first is None or start < first else first
        kind = run_kind(run, queue_passed)
        if kind is None:
            skipped += 1
            continue
        conclusion = run.get("conclusion") or "unfinished"
        by_month[start.strftime("%Y-%m")].append((conclusion, (end - start).total_seconds()))
        by_kind[kind].append(conclusion)
        if conclusion in ("success", "failure"):
            weeks[monday(start.date())][conclusion] += 1

    def rate(conclusions: list[str]) -> str:
        done = [c for c in conclusions if c in ("success", "failure")]
        return pct(sum(c == "success" for c in done), len(done))

    months = []
    for month in sorted(by_month):
        rows = by_month[month]
        done = [r for r in rows if r[0] in ("success", "failure")]
        minutes = statistics.median(r[1] for r in done) / 60 if done else 0.0
        months.append((month, len(rows), rate([r[0] for r in rows]), f"{minutes:.0f} min"))
    every = [c for v in by_kind.values() for c in v]
    return {
        "since": first.date() if first else None,
        "months": months,
        "total": len(every),
        "success": rate(every),
        "kinds": {k: (len(v), rate(v)) for k, v in by_kind.items()},
        "skipped": skipped,
        "weeks": weeks,
    }


def lane_numbers(lanes: Path) -> dict[str, Any]:
    cycles: Counter[str] = Counter()
    outcomes: Counter[str] = Counter()
    tiers: Counter[str] = Counter()
    groups: dict[str, Counter[str]] = defaultdict(Counter)
    week_agents: Counter[date] = Counter()
    week_tokens: Counter[date] = Counter()
    first: datetime | None = None
    agents = tokens = rechecks = stops_gone = reported = 0
    for path in sorted(lanes.glob("*.jsonl")):
        lane = path.stem if path.stem in LANES else "other"
        for line in read_lines(path):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict) or entry.get("action") in NOT_CYCLES:
                continue
            cycles[lane] += 1
            if entry.get("land") == "started":
                outcome = "land started"
            elif isinstance(entry.get("outcome"), str):
                outcome = entry["outcome"].replace("_", " ")
            else:
                outcome = "other"
            outcomes[outcome] += 1
            groups[lane][OUTCOME_GROUPS.get(outcome, "other")] += 1
            ts = parse_ts(entry["ts"]) if isinstance(entry.get("ts"), str) else None
            if ts and (first is None or ts < first):
                first = ts
            if isinstance(entry.get("tier"), str):
                tiers[entry["tier"]] += 1
            if isinstance(entry.get("agents"), int) and isinstance(entry.get("tokens"), int):
                reported += 1
                agents += entry["agents"]
                tokens += entry["tokens"]
                if ts:
                    week_agents[monday(ts.date())] += entry["agents"]
                    week_tokens[monday(ts.date())] += entry["tokens"]
            after = entry.get("metric_after")
            if lane == "access" and entry.get("action") == "recheck" and isinstance(after, int):
                rechecks += 1
                stops_gone += after
    return {
        "cycles": cycles,
        "outcomes": outcomes,
        "tiers": tiers,
        "agents": agents,
        "tokens": tokens,
        "reported": reported,
        "rechecks": rechecks,
        "stops_gone": stops_gone,
        "groups": groups,
        "week_agents": week_agents,
        "week_tokens": week_tokens,
        "since": first.date() if first else None,
    }


# Counted in this checkout, so the number matches the tests a reader can see here.
def count_tests(repo: Path) -> int:
    return sum(
        len(TEST_DEF.findall(path.read_text(errors="replace")))
        for path in (repo / "backend/tests").rglob("*.py")
    )


# Charts. Same card as the diagrams in docs/images; categorical colors in the palette's fixed
# order. Pass and fail take slots 1 and 2 rather than green and red, which collapse under
# red-green color blindness.
WIDTH = 1000
INK = "#111827"
INK_2 = "#6b7280"
GRID = "#e7e7e7"
AXIS = "#c2c2c2"
SERIES = ("#257de0", "#f47230", "#00b894", "#f2a600")
OTHER = "#a3a3a3"
GAP = 2.0
STYLE = """
      text { font-family: -apple-system, 'Segoe UI', Helvetica, Arial, sans-serif; }
      .h1 { font-size: 17px; font-weight: 600; fill: #111827; }
      .sub { font-size: 12px; fill: #6b7280; }
      .tick { font-size: 11px; fill: #6b7280; font-variant-numeric: tabular-nums; }
      .lbl { font-size: 12px; fill: #374151; }
      .val { font-size: 11.5px; font-weight: 600; fill: #111827; }
      .note { font-size: 11px; fill: #6b7280; }
      .kpi { font-size: 34px; font-weight: 600; fill: #111827; }
      .kpi-l { font-size: 12px; font-weight: 600; fill: #1f2937; }
      .kpi-s { font-size: 11px; fill: #6b7280; }"""

Series = tuple[str, str, list[float]]


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def num(value: float) -> str:
    return f"{value:,.0f}"


def compact(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M".replace(".0M", "M")
    if value >= 10_000:
        return f"{value / 1000:.0f}K"
    return num(value)


def week_label(day: date) -> str:
    return f"{day:%b} {day.day}"


def weeks_between(first: date, last: date) -> list[date]:
    start, end = monday(first), monday(last)
    return [start + timedelta(weeks=i) for i in range((end - start).days // 7 + 1)]


def axis_top(peak: float) -> tuple[float, float]:
    """A clean axis maximum and step covering peak in about five steps."""
    raw = max(peak, 1) / 5
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if raw <= m * mag)
    step = max(step, 1)
    return step * math.ceil(max(peak, 1) / step), step


def column(x: float, top: float, width: float, height: float, *, color: str, rounded: bool) -> str:
    """A column square at its base, with 4px rounded corners on its data end when rounded."""
    r = min(4.0, height, width / 2) if rounded else 0.0
    bottom = top + height
    return (
        f'<path d="M{x:.1f},{bottom:.1f} V{top + r:.1f} Q{x:.1f},{top:.1f} {x + r:.1f},{top:.1f} '
        f"H{x + width - r:.1f} Q{x + width:.1f},{top:.1f} {x + width:.1f},{top + r:.1f} "
        f'V{bottom:.1f} Z" fill="{color}"/>'
    )


def bar(left: float, y: float, length: float, thick: float, *, color: str, rounded: bool) -> str:
    """A horizontal bar square at its base, rounded on its right (data) end when rounded."""
    r = min(4.0, length, thick / 2) if rounded else 0.0
    right = left + length
    return (
        f'<path d="M{left:.1f},{y:.1f} H{right - r:.1f} '
        f"Q{right:.1f},{y:.1f} {right:.1f},{y + r:.1f} "
        f"V{y + thick - r:.1f} Q{right:.1f},{y + thick:.1f} {right - r:.1f},{y + thick:.1f} "
        f'H{left:.1f} Z" fill="{color}"/>'
    )


def legend(right: float, y: float, entries: list[tuple[str, str]]) -> list[str]:
    """Swatch-and-name entries laid out leftward from right, so they end flush with the card."""
    out: list[str] = []
    x = right
    for name, color in reversed(entries):
        x -= len(name) * 6.4 + 4
        out.append(f'<text class="lbl" x="{x:.1f}" y="{y + 4:.1f}">{esc(name)}</text>')
        out.append(
            f'<rect x="{x - 16:.1f}" y="{y - 5:.1f}" width="10" height="10" rx="2.5" '
            f'fill="{color}"/>'
        )
        x -= 34
    return out


def columns(
    box: tuple[float, float, float, float],
    weeks: list[date],
    series: list[Series],
    *,
    marker: tuple[date, str] | None = None,
    direct: bool = False,
) -> list[str]:
    """Stacked weekly columns inside box (the plot area; ticks and labels sit outside it).
    Only the busiest and the latest week carry their total; the table under the chart has the rest.
    """
    x0, y0, x1, y1 = box
    totals = [sum(values[i] for _, _, values in series) for i in range(len(weeks))]
    top, step = axis_top(max(totals, default=0))
    scale = (y1 - y0) / top
    band = (x1 - x0) / max(len(weeks), 1)
    width = min(24.0, band * 0.6)
    use_compact = top >= 10_000
    out: list[str] = []
    for i in range(int(top / step) + 1):
        y = y1 - i * step * scale
        if i:
            out.append(f'<line x1="{x0}" x2="{x1}" y1="{y:.1f}" y2="{y:.1f}" stroke="{GRID}"/>')
        tick = compact(i * step) if use_compact else num(i * step)
        out.append(
            f'<text class="tick" x="{x0 - 10}" y="{y + 4:.1f}" text-anchor="end">{tick}</text>'
        )
    out.append(f'<line x1="{x0}" x2="{x1}" y1="{y1}" y2="{y1}" stroke="{AXIS}"/>')
    every = max(1, math.ceil(46 / band))
    labelled = (
        {max(range(len(totals)), key=totals.__getitem__), len(totals) - 1} if totals else set()
    )
    for i, week in enumerate(weeks):
        cx = x0 + band * (i + 0.5)
        segments = [(color, values[i]) for _, color, values in series if values[i] > 0]
        done = 0.0
        for k, (color, value) in enumerate(segments):
            base = y1 - done * scale - (GAP if k else 0)
            seg_top = y1 - (done + value) * scale
            done += value
            if base - seg_top > 0.3:
                out.append(
                    column(
                        cx - width / 2,
                        seg_top,
                        width,
                        base - seg_top,
                        color=color,
                        rounded=k == len(segments) - 1,
                    )
                )
        if (len(weeks) - 1 - i) % every == 0:
            out.append(
                f'<text class="tick" x="{cx:.1f}" y="{y1 + 18}" text-anchor="middle">'
                f"{week_label(week)}</text>"
            )
        if i in labelled and totals[i]:
            text = compact(totals[i]) if use_compact else num(totals[i])
            out.append(
                f'<text class="val" x="{cx:.1f}" y="{y1 - totals[i] * scale - 7:.1f}" '
                f'text-anchor="middle">{text}</text>'
            )
    if marker and weeks and weeks[0] <= marker[0] <= weeks[-1] + timedelta(days=6):
        mx = x0 + band * weeks.index(monday(marker[0]))
        out.append(
            f'<line x1="{mx:.1f}" x2="{mx:.1f}" y1="{y0 - 26}" y2="{y1}" stroke="{INK_2}" '
            f'stroke-width="1"/>'
        )
        out.append(f'<text class="note" x="{mx + 6:.1f}" y="{y0 - 16}">{esc(marker[1])}</text>')
    if direct and weeks:
        out += series_names(x0 + band * (len(weeks) - 0.5) + width / 2, y1, scale, series)
    return out


def series_names(edge: float, base: float, scale: float, series: list[Series]) -> list[str]:
    """Names each series beside the last column (its right edge at edge); a leader line keeps a
    name nudged clear of its neighbour tied to its segment."""
    names: list[tuple[float, str]] = []
    done = 0.0
    for name, _, values in series:
        if values[-1] > 0:
            names.append((base - (done + values[-1] / 2) * scale, name))
            done += values[-1]
    names.sort(reverse=True)
    placed: list[float] = []
    for y, _ in names:
        placed.append(min(y, placed[-1] - 15) if placed else y)
    out: list[str] = []
    for (y, name), ty in zip(names, placed, strict=True):
        out.append(
            f'<path d="M{edge + 3:.1f},{y:.1f} L{edge + 12:.1f},{ty:.1f}" stroke="{AXIS}" '
            'fill="none"/>'
        )
        out.append(f'<text class="lbl" x="{edge + 16:.1f}" y="{ty + 4:.1f}">{esc(name)}</text>')
    return out


def card(
    height: float, title: str, subtitle: str, desc: str, body: list[str], *, notes: list[str]
) -> str:
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {height:.0f}" '
        f'width="{WIDTH}" height="{height:.0f}" role="img" aria-labelledby="title desc">',
        f'  <title id="title">{esc(title)}</title>',
        f'  <desc id="desc">{esc(desc)}</desc>',
        f"  <defs>\n    <style>{STYLE}\n    </style>",
        '    <filter id="shadow" x="-10%" y="-20%" width="120%" height="150%">',
        '      <feGaussianBlur in="SourceAlpha" stdDeviation="2.5"/>',
        '      <feOffset dy="2" result="blur"/>',
        '      <feComponentTransfer><feFuncA type="linear" slope="0.10"/></feComponentTransfer>',
        '      <feMerge><feMergeNode/><feMergeNode in="SourceGraphic"/></feMerge>',
        "    </filter>",
        "  </defs>",
        f'  <rect x="0.5" y="0.5" width="{WIDTH - 1}" height="{height - 1:.0f}" rx="16" '
        f'fill="#ffffff" stroke="#e5e7eb"/>',
        f'  <text class="h1" x="32" y="42">{esc(title)}</text>',
    ]
    if subtitle:
        lines.append(f'  <text class="sub" x="32" y="64">{esc(subtitle)}</text>')
    lines += [f"  {part}" for part in body]
    for i, note in enumerate(notes):
        y = height - 22 - 16 * (len(notes) - 1 - i)
        lines.append(f'  <text class="note" x="32" y="{y:.0f}">{esc(note)}</text>')
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def headline_svg(
    land: dict[str, Any], git: dict[str, Any], lanes: dict[str, Any], tests: int
) -> str:
    finished = land["landed"] + land["failed"]
    tiles = [
        ("Commits on main", num(git.get("commits", 0)), f"{git.get('first')} to {git.get('last')}"),
        (
            "Landed via the queue",
            num(land["landed_shas"]),
            f"{pct(land['landed'], finished)} of {num(finished)} land attempts",
        ),
        ("pytest test functions", num(tests), "in backend/tests"),
        (
            "Lane-loop cycles",
            num(sum(lanes["cycles"].values())),
            f"{num(lanes['agents'])} agents run",
        ),
        (
            "Targeted stops gone",
            num(lanes["stops_gone"]),
            f"on {lanes['rechecks']} rechecks of real forms",
        ),
    ]
    gap, left = 14.0, 32.0
    width = (WIDTH - 2 * left - gap * (len(tiles) - 1)) / len(tiles)
    body: list[str] = []
    for i, (label, value, sub) in enumerate(tiles):
        x = left + i * (width + gap)
        body += [
            f'<rect x="{x:.1f}" y="68" width="{width:.1f}" height="112" rx="12" fill="#f8fafc" '
            f'stroke="#e5e7eb" filter="url(#shadow)"/>',
            f'<text class="kpi-l" x="{x + 18:.1f}" y="96">{esc(label)}</text>',
            f'<text class="kpi" x="{x + 18:.1f}" y="139">{esc(value)}</text>',
            f'<text class="kpi-s" x="{x + 18:.1f}" y="164">{esc(sub)}</text>',
        ]
    since = land["since"]
    notes = [
        f"Merge queue ledger since {since}; agents counted on the {lanes['reported']} cycles that "
        "record them. Details and tables: docs/numbers.md."
    ]
    desc = "; ".join(f"{label}: {value} ({sub})" for label, value, sub in tiles)
    return card(228, "Teky in numbers", "", desc, body, notes=notes)


def commits_svg(git: dict[str, Any], today: date) -> str:
    by_monday: Counter[date] = git["by_monday"]
    weeks = weeks_between(min(by_monday), today)
    values = [float(by_monday[w]) for w in weeks]
    body = columns(
        (80, 116, 940, 336),
        weeks,
        [("commits", SERIES[0], values)],
        marker=(QUEUE_START, f"merge queue from {QUEUE_START}"),
    )
    desc = "Commits per week: " + ", ".join(
        f"week of {w}: {v:.0f}" for w, v in zip(weeks, values, strict=True)
    )
    return card(
        412,
        "Commits on main per week",
        f"{git['commits']:,} commits from {git['first']} to {git['last']}; weeks start Monday",
        desc,
        body,
        notes=[f"The last week runs to {today}."],
    )


def queue_svg(land: dict[str, Any], today: date) -> str:
    weeks_data: dict[date, Counter[str]] = land["weeks"]
    weeks = weeks_between(min(weeks_data), today)
    landed = [float(weeks_data.get(w, Counter())["landed"]) for w in weeks]
    failed = [float(weeks_data.get(w, Counter())["failed"]) for w in weeks]
    series: list[Series] = [("landed", SERIES[0], landed), ("failed", SERIES[1], failed)]
    body = legend(968, 64, [("landed", SERIES[0]), ("failed", SERIES[1])])
    body += columns((80, 104, 880, 324), weeks, series, direct=True)
    desc = "Land attempts per week: " + ", ".join(
        f"week of {w}: {a:.0f} landed, {b:.0f} failed"
        for w, a, b in zip(weeks, landed, failed, strict=True)
    )
    return card(
        400,
        "Merge-queue land attempts per week",
        f"{land['landed']} landed, {land['failed']} failed "
        f"({pct(land['landed'], land['landed'] + land['failed'])} landed)",
        desc,
        body,
        notes=[
            f"The queue started on {QUEUE_START}; its ledger starts on {land['since']}. "
            "A failed land leaves main untouched."
        ],
    )


def ci_svg(ci: dict[str, Any], today: date) -> str:
    weeks_data: dict[date, Counter[str]] = ci["weeks"]
    weeks = weeks_between(min(weeks_data), today)
    passed = [float(weeks_data.get(w, Counter())["success"]) for w in weeks]
    failed = [float(weeks_data.get(w, Counter())["failure"]) for w in weeks]
    series: list[Series] = [("passed", SERIES[0], passed), ("failed", SERIES[1], failed)]
    body = legend(968, 64, [("passed", SERIES[0]), ("failed", SERIES[1])])
    body += columns(
        (80, 104, 880, 324),
        weeks,
        series,
        marker=(QUEUE_START, f"merge queue from {QUEUE_START}"),
        direct=True,
    )
    desc = "CI runs that ran checks, per week: " + ", ".join(
        f"week of {w}: {a:.0f} passed, {b:.0f} failed"
        for w, a, b in zip(weeks, passed, failed, strict=True)
    )
    return card(
        416,
        "CI runs that ran checks, per week",
        f"{ci['total']} runs, {ci['success']} passed",
        desc,
        body,
        notes=[
            f"GitHub's run history here starts on {ci['since']}. Cancelled runs and the "
            f"{ci['skipped']} pushes to main that skipped every check are left out.",
            "From 2026-10-27 to 2026-11-18 checks ran locally in a pre-push hook, not on GitHub.",
        ],
    )


def lanes_svg(lanes: dict[str, Any]) -> str:
    groups: dict[str, Counter[str]] = lanes["groups"]
    rows = [lane for lane in (*LANES, "other") if groups.get(lane)]
    colors = dict(zip(GROUPS, (*SERIES, OTHER), strict=True))
    totals = {lane: sum(groups[lane].values()) for lane in rows}
    top, step = axis_top(max(totals.values(), default=0))
    x0, x1, y0, pitch, thick = 120.0, 900.0, 112.0, 46.0, 24.0
    scale = (x1 - x0) / top
    y1 = y0 + pitch * len(rows)
    body = legend(968, 64, [(g, colors[g]) for g in GROUPS])
    for i in range(int(top / step) + 1):
        x = x0 + i * step * scale
        if i:
            body.append(
                f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{y0 - 8}" y2="{y1}" stroke="{GRID}"/>'
            )
        body.append(
            f'<text class="tick" x="{x:.1f}" y="{y1 + 18:.1f}" text-anchor="middle">'
            f"{num(i * step)}</text>"
        )
    body.append(f'<line x1="{x0}" x2="{x0}" y1="{y0 - 8}" y2="{y1}" stroke="{AXIS}"/>')
    for r, lane in enumerate(rows):
        y = y0 + r * pitch + (pitch - thick) / 2 - 4
        body.append(
            f'<text class="lbl" x="{x0 - 14}" y="{y + thick / 2 + 4:.1f}" text-anchor="end">'
            f"{esc(lane)}</text>"
        )
        segments = [(colors[g], groups[lane][g]) for g in GROUPS if groups[lane][g]]
        done = 0.0
        for k, (color, value) in enumerate(segments):
            left = x0 + done * scale + (GAP if k else 0)
            right = x0 + (done + value) * scale
            done += value
            if right - left > 0.3:
                body.append(
                    bar(left, y, right - left, thick, color=color, rounded=k == len(segments) - 1)
                )
        body.append(
            f'<text class="val" x="{x0 + done * scale + 8:.1f}" y="{y + thick / 2 + 4:.1f}">'
            f"{num(done)}</text>"
        )
    desc = "Lane-loop cycles by lane and outcome: " + "; ".join(
        f"{lane}: " + ", ".join(f"{g} {groups[lane][g]}" for g in GROUPS if groups[lane][g])
        for lane in rows
    )
    return card(
        y1 + 80,
        "Lane-loop cycles by lane and outcome",
        f"{sum(totals.values())} cycles since {lanes['since']}",
        desc,
        body,
        notes=[
            "Needed a decision: sent to me, or still blocked after review. "
            "Only the access lane rechecks real forms."
        ],
    )


def agents_svg(lanes: dict[str, Any], today: date) -> str:
    agents: Counter[date] = lanes["week_agents"]
    tokens: Counter[date] = lanes["week_tokens"]
    weeks = weeks_between(min(agents), today)
    body = [
        '<text class="lbl" x="80" y="104" font-weight="600">Agents run</text>',
        '<text class="lbl" x="560" y="104" font-weight="600">Output tokens</text>',
    ]
    body += columns(
        (80, 132, 440, 312), weeks, [("agents", SERIES[0], [float(agents[w]) for w in weeks])]
    )
    body += columns(
        (560, 132, 940, 312), weeks, [("tokens", SERIES[0], [float(tokens[w]) for w in weeks])]
    )
    desc = "Per week: " + ", ".join(
        f"week of {w}: {agents[w]} agents, {tokens[w]:,} output tokens" for w in weeks
    )
    return card(
        392,
        "Lane-loop agents and output tokens per week",
        f"{num(lanes['agents'])} agents, {compact(lanes['tokens'])} output tokens in all",
        desc,
        body,
        notes=[
            f"Counted on the {lanes['reported']} of {sum(lanes['cycles'].values())} cycles whose "
            "ledger line records them."
        ],
    )


def ratings_svg() -> str:
    values = [float(v) for v in RATINGS_EVAL]
    x0, x1, y0, y1 = 120.0, 880.0, 96.0, 216.0
    low, high, step = 0.75, 0.95, 0.05
    scale = (y1 - y0) / (high - low)
    body: list[str] = []
    for i in range(round((high - low) / step) + 1):
        tick = low + i * step
        y = y1 - (tick - low) * scale
        stroke = AXIS if i == 0 else GRID
        body.append(f'<line x1="{x0}" x2="{x1}" y1="{y:.1f}" y2="{y:.1f}" stroke="{stroke}"/>')
        body.append(
            f'<text class="tick" x="{x0 - 10}" y="{y + 4:.1f}" text-anchor="end">{tick:.2f}</text>'
        )
    xs = [x0 + 60 + i * (x1 - x0 - 120) / max(len(values) - 1, 1) for i in range(len(values))]
    ys = [y1 - (v - low) * scale for v in values]
    path = f"M{xs[0]:.1f},{ys[0]:.1f}" + "".join(
        f" H{x:.1f} V{y:.1f}" for x, y in zip(xs[1:], ys[1:], strict=True)
    )
    body.append(
        f'<path d="{path}" fill="none" stroke="{SERIES[0]}" stroke-width="2" '
        'stroke-linejoin="round" stroke-linecap="round"/>'
    )
    for i, (x, y, text) in enumerate(zip(xs, ys, RATINGS_EVAL, strict=True)):
        body.append(
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="{SERIES[0]}" '
            'stroke="#ffffff" stroke-width="2"/>'
        )
        body.append(
            f'<text class="val" x="{x:.1f}" y="{y - 12:.1f}" text-anchor="middle">{text}</text>'
        )
        body.append(
            f'<text class="tick" x="{x:.1f}" y="{y1 + 18}" text-anchor="middle">run {i + 1}</text>'
        )
    return card(
        292,
        "Scoring agreement with my own ratings (ratings-eval)",
        f"{RATINGS_EVAL[0]} to {RATINGS_EVAL[-1]} across the scoring lane's landed changes",
        "ratings-eval agreement by run: " + ", ".join(RATINGS_EVAL),
        body,
        notes=[
            "Recorded by hand from the ratings-eval runs, not computed by this script. "
            "The axis starts at 0.75."
        ],
    )


def write_charts(
    images: Path,
    *,
    land: dict[str, Any],
    git: dict[str, Any],
    ci: dict[str, Any] | None,
    lanes: dict[str, Any],
    tests: int,
    today: date,
) -> list[str]:
    charts = {"headline": headline_svg(land, git, lanes, tests), "ratings": ratings_svg()}
    if git:
        charts["commits"] = commits_svg(git, today)
    if land["weeks"]:
        charts["queue"] = queue_svg(land, today)
    if ci and ci["weeks"]:
        charts["ci"] = ci_svg(ci, today)
    if lanes["groups"]:
        charts["lanes"] = lanes_svg(lanes)
    if lanes["week_agents"]:
        charts["agents"] = agents_svg(lanes, today)
    images.mkdir(parents=True, exist_ok=True)
    for name, svg in charts.items():
        (images / f"numbers-{name}.svg").write_text(svg)
    return sorted(charts)


def render(
    land: dict[str, Any],
    git: dict[str, Any],
    ci: dict[str, Any] | None,
    lanes: dict[str, Any],
    *,
    tests: int,
    charts: list[str],
    today: date,
) -> str:
    def chart(name: str, alt: str) -> list[str]:
        return [f"![{alt}](images/numbers-{name}.svg)", ""] if name in charts else []

    out = [
        "# Teky in numbers",
        "",
        f"Generated on {today.isoformat()} by `scripts/public_numbers.py` from the merge queue's",
        "ledger, the lane loop's ledgers, git history and GitHub Actions. Counts only. The",
        "charts come from the same run; the lists and tables under each are their exact values.",
        "",
        *chart("headline", "Teky in numbers"),
        "## History",
        "",
        *chart("commits", "Commits on main per week"),
    ]
    if git:
        out += [
            f"- Commits on main: {git['commits']}, from {git['first']} to {git['last']}",
            f"- Commits per week: median {git['per_week_median']:g}, busiest week "
            f"{git['per_week_max']} (over {git['weeks']} weeks)",
            f"- pytest test functions in `backend/tests`: {tests:,}",
        ]
    else:
        out.append("- Git history: not available")
    finished = land["landed"] + land["failed"]
    since = f" (ledger since {land['since']})" if land["since"] else ""
    out += [
        "",
        "## Merge queue (`scripts/land.sh`)",
        "",
        *chart("queue", "Merge-queue land attempts per week"),
        f"- Land attempts{since}: {land['landed']} landed, {land['failed']} failed "
        f"({pct(land['landed'], finished)} landed); {land['landed_shas']} distinct commits landed",
        "- Main only moves to a sha whose CI passed, so a failed land leaves main untouched",
        f"- Flaky tests recorded (failed once, passed on the automatic rerun): {land['flakes']}",
        f"- Dependabot updates landed through the queue: {land['dependabot_landed']}",
        "",
        "## CI (self-hosted runners)",
        "",
        *chart("ci", "CI runs that ran checks, per week"),
    ]
    if ci is None:
        out.append("GitHub Actions history was not available when this was generated.")
    else:
        kinds = ci["kinds"]
        labels = (
            ("queue", "Merge-queue runs (`queue/*` branches, the run a land waits for)"),
            ("full", "Nightly and manual runs (every check)"),
            ("push", "Pushes to main that didn't come through the queue"),
        )
        out += [
            f"- `ci` runs that ran checks since {ci['since']}: {ci['total']}, "
            f"{ci['success']} passed",
        ]
        out += [
            f"  - {text}: {kinds[k][0]}, {kinds[k][1]} passed" for k, text in labels if k in kinds
        ]
        out += [
            f"- Not counted: {ci['skipped']} pushes to main of a sha that had already passed on",
            "  its queue branch, where `ci` skips every check",
            "- Passed is the share of runs that finished with a pass or a fail (cancelled runs",
            "  left out)",
            "",
            "| Month | Runs | Passed | Median time, start to finish (waits included) |",
            "| --- | ---: | ---: | ---: |",
        ]
        out += [f"| {m} | {n} | {ok} | {d} |" for m, n, ok, d in ci["months"]]
    cycles: Counter[str] = lanes["cycles"]
    out += [
        "",
        "## Lane loop",
        "",
        *chart("lanes", "Lane-loop cycles by lane and outcome"),
        "| Lane | " + " | ".join(g.capitalize() for g in GROUPS) + " |",
        "| --- |" + " ---: |" * len(GROUPS),
        *(
            f"| {lane} | " + " | ".join(str(lanes["groups"][lane][g]) for g in GROUPS) + " |"
            for lane in (*LANES, "other")
            if lanes["groups"].get(lane)
        ),
        "",
        "| Cycle outcome | Count |",
        "| --- | ---: |",
        *(f"| {name} | {n} |" for name, n in lanes["outcomes"].most_common()),
        "",
        "| Review tier (`scripts/review-tier.py`) | Count |",
        "| --- | ---: |",
        *(f"| {name} | {n} |" for name, n in lanes["tiers"].most_common()),
        "",
        *chart("agents", "Lane-loop agents and output tokens per week"),
        f"- Cycles: {sum(cycles.values())} "
        f"({', '.join(f'{lane} {cycles[lane]}' for lane in (*LANES, 'other') if cycles[lane])})",
        f"- Agents run: {lanes['agents']}; output tokens: {lanes['tokens']:,} (over the "
        f"{lanes['reported']} cycles whose ledger line records them)",
        f"- Lane A rechecks on real forms after a land: {lanes['rechecks']}, "
        f"{lanes['stops_gone']} targeted stops gone in all",
        "",
        *chart("ratings", "Scoring agreement with my own ratings"),
        f"- Scoring metric (ratings-eval agreement with my own ratings): "
        f"{' -> '.join(RATINGS_EVAL)} across lane C's changes (recorded by hand, not computed)",
    ]
    out += week_table(land, git, ci, lanes, today)
    return "\n".join(out) + "\n"


def week_table(
    land: dict[str, Any],
    git: dict[str, Any],
    ci: dict[str, Any] | None,
    lanes: dict[str, Any],
    today: date,
) -> list[str]:
    """The weekly charts' values as one table."""
    commits: Counter[date] = git.get("by_monday", Counter())
    lands: dict[date, Counter[str]] = land["weeks"]
    runs: dict[date, Counter[str]] = ci["weeks"] if ci else {}
    agents: Counter[date] = lanes["week_agents"]
    starts = [min(d) for d in (commits, lands, runs, agents) if d]
    if not starts:
        return []
    out = [
        "",
        "## Week by week",
        "",
        "Weeks start Monday. Blank: no ledger or history for that week yet.",
        "",
        "| Week of | Commits on main | Lands landed | Lands failed | CI passed | CI failed "
        "| Lane-loop agents | Output tokens |",
        "| --- |" + " ---: |" * 7,
    ]
    for week in weeks_between(min(starts), today):
        cells = [
            str(commits[week]) if commits else "",
            *(
                str(lands[week][s]) if lands and week >= min(lands) else ""
                for s in ("landed", "failed")
            ),
            *(
                str(runs[week][s]) if runs and week >= min(runs) else ""
                for s in ("success", "failure")
            ),
            *(
                f"{c[week]:,}" if agents and week >= min(agents) else ""
                for c in (agents, lanes["week_tokens"])
            ),
        ]
        out.append(f"| {week} | " + " | ".join(cells) + " |")
    return out


def main() -> None:
    home = Path.home()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--land", type=Path, default=home / ".cache/teky/land")
    parser.add_argument("--lanes", type=Path, default=home / "teky/.notes/lanes")
    parser.add_argument("--repo", type=Path, default=home / "teky")
    parser.add_argument("--gh-repo", default="maddoxrjohnson/teky")
    parser.add_argument(
        "--out", type=Path, default=Path(__file__).parent.parent / "docs/numbers.md"
    )
    args = parser.parse_args()
    runs = gh_runs(args.gh_repo)
    land, git = land_numbers(args.land), git_numbers(args.repo)
    ci = ci_numbers(runs) if runs is not None else None
    lanes, tests = lane_numbers(args.lanes), count_tests(Path(__file__).resolve().parent.parent)
    today = datetime.now(UTC).date()
    charts = write_charts(
        args.out.parent / "images", land=land, git=git, ci=ci, lanes=lanes, tests=tests, today=today
    )
    args.out.write_text(render(land, git, ci, lanes, tests=tests, charts=charts, today=today))


if __name__ == "__main__":
    main()
