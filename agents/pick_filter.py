"""Drop backlog clusters lane A must not pick, before any ranking.

Dropped: a cluster whose key (or its adapter | reason part, or its label) appears in a
.notes/refine/parked.md line or starts with a `backticked` key in one, or whose label equals the
label part of a backticked `adapter | reason | label` key, whatever the reason says (RESOLVED/UNPARKED
lines don't count), or appears under "## Open" in decisions.md; whose key contains a "keys" entry of a guidance.json entry with "skip": true, or one
of the exclude substrings; or that is the item of an access.jsonl line with "land": null from the
last 7 days. Then "held": a fixable cluster whose every app is also in a policy cluster dropped
as parked, open or skip, since no recheck of it can get past that stop.

Usage: python3 .claude/workflows/pick_filter.py '<json list of exclude keys>' [root] [backlog dir]
Writes <backlog dir, default var/practice>/pick-backlog.json (the kept clusters, backlog.json's format) and prints
{"kept": n, "dropped": {reason: [first 80 characters of each key, lowercased]}}.
"""

import datetime
import json
import pathlib
import re
import sys

exclude = [x.lower() for x in json.loads(sys.argv[1])] if len(sys.argv) > 1 else []
root = pathlib.Path(sys.argv[2] if len(sys.argv) > 2 else ".")
backlog_dir = sys.argv[3] if len(sys.argv) > 3 else "var/practice"


def norm(s):
    s = s.lower().replace("’", "'")
    s = re.sub(r"\d+", "#", s)
    s = re.sub(r"[`\"*]", "", s)
    return re.sub(r"\s+", " ", s).strip()


def read(rel):
    p = root / rel
    return p.read_text() if p.exists() else ""


backlog = json.loads(read(f"{backlog_dir}/backlog.json") or "[]")
parked_raw = [
    line
    for line in read(".notes/refine/parked.md").splitlines()
    if line.startswith("- ") and not re.search(r"\b(RESOLVED|UNPARKED)\b", line)
]
parked = [norm(line) for line in parked_raw]
# A `backticked` key in a parked line parks every cluster whose key starts with it.
parked_prefixes = [norm(q) for line in parked_raw for q in re.findall(r"`([^`]+)`", line) if len(q) >= 20]
# The reason part is model-written and reworded on every run; the label is the page's own text.
parked_labels = {
    parts[2]
    for q in parked_prefixes
    if len(parts := q.split(" | ", 2)) == 3 and len(parts[2]) >= 12
}
decisions = read(".notes/refine/decisions.md")
m = re.search(r"^## Open\n(.*?)(?=^## |\Z)", decisions, re.S | re.M)
open_lines = [norm(line) for line in (m.group(1) if m else "").splitlines() if line.strip()]
guidance = json.loads(read(".notes/refine/guidance.json") or "[]")
skip_keys = [k.lower() for g in guidance if g.get("skip") for k in g["keys"]]

since = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=7)
failed = set()
for line in read(".notes/lanes/access.jsonl").splitlines():
    try:
        e = json.loads(line)
        ts = datetime.datetime.fromisoformat(e["ts"].replace("Z", "+00:00"))
    except (ValueError, KeyError, TypeError):
        continue
    if e.get("item") and "land" in e and e["land"] is None and ts >= since:
        failed.add(norm(e["item"]))


def matches(c, lines):
    key = norm(c["key"])
    head = norm(f"{c['adapter']} | {c['reason']}")
    label = norm(c.get("label") or "")
    for line in lines:
        if key in line:
            return True
        # adapter | reason alone only when the reason says something specific.
        if len(norm(c["reason"])) >= 25 and head in line:
            return True
        if len(label) >= 15 and label in line and norm(c["adapter"]) in line:
            return True
    return False


def why_dropped(c):
    k = c["key"].lower()
    if (
        matches(c, parked)
        or any(norm(c["key"]).startswith(q) for q in parked_prefixes)
        or norm(c.get("label") or "") in parked_labels
    ):
        return "parked"
    if matches(c, open_lines):
        return "open_decision"
    if any(s in k for s in skip_keys):
        return "guidance_skip"
    if any(x in k for x in exclude):
        return "exclude"
    if any(norm(c["key"]).startswith(f) or f.startswith(norm(c["key"])) for f in failed):
        return "failed_recently"
    return None


dropped = {}
kept = []
blocked_apps = set()
for c in backlog:
    why = why_dropped(c)
    if why:
        dropped.setdefault(why, []).append(c["key"].lower()[:80])
        # A policy stop (closed, CAPTCHA, sign-in) ends the run before the form, so a recheck
        # can't show a fix on that app; a personal stop still lets the rest of the form fill.
        if why in ("parked", "open_decision", "guidance_skip") and c["kind"] == "policy":
            blocked_apps.update(c["application_ids"])
    else:
        kept.append(c)

FIXABLE = ("mechanical", "link_miss", "answerable")
final = []
for c in kept:
    if c["kind"] in FIXABLE and c["application_ids"] and set(c["application_ids"]) <= blocked_apps:
        dropped.setdefault("held", []).append(c["key"].lower()[:80])
    else:
        final.append(c)

(root / backlog_dir / "pick-backlog.json").write_text(json.dumps(final, indent=1))
print(json.dumps({"kept": len(final), "dropped": dropped}))
