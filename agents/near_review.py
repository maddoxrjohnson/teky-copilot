"""Rank backlog clusters by how many of their apps they hold back from Review.

near_review = apps where this cluster is the only remaining stop that isn't
policy-blocked (other stops on the app are all answered by guidance keys).
Usage: python3 .claude/workflows/near_review.py '<json list of guidance keys>' '<json list of exclude keys>' [backlog dir, default var/practice]
Prints JSON {cluster key: near_review} for clusters with near_review > 0.
"""

import collections
import json
import sys

guidance = json.loads(sys.argv[1]) if len(sys.argv) > 1 else []
exclude = json.loads(sys.argv[2]) if len(sys.argv) > 2 else []
backlog = json.load(open(f"{sys.argv[3] if len(sys.argv) > 3 else 'var/practice'}/backlog.json"))

stops = collections.defaultdict(list)
for c in backlog:
    for a in c["application_ids"]:
        stops[a].append(c)


def answered(c):
    return any(k in c["key"] for k in guidance)


FIXABLE = ("mechanical", "link_miss", "answerable")
near = collections.Counter()
for cs in stops.values():
    # Policy stops and unanswered personal stops hold the app back whatever else gets fixed.
    if any(c["kind"] not in FIXABLE and not answered(c) for c in cs):
        continue
    # Excluded fixable clusters are already fixed or parked; they don't count as a stop here.
    open_ = [c for c in cs if not (c["kind"] in FIXABLE and any(x in c["key"] for x in exclude))]
    if len(open_) == 1:
        near[open_[0]["key"]] += 1

print(json.dumps(dict(near.most_common())))
