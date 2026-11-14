#!/usr/bin/env bash
# Fails when a built image holds personal or local files that .dockerignore and the Dockerfiles
# are meant to keep out. Usage: scripts/check-image-files.sh <image>...
set -euo pipefail

(($#)) || { echo "usage: $0 <image>..." >&2; exit 2; }

# Runs inside the image as root, so nothing is unreadable, and sticks to what both Debian's and
# busybox's find support.
# /data/secrets is created empty for the prod volume, so only a secrets dir with files counts,
# and a var/ only counts inside the app's own directories, not the system's /var.
probe='
fail() { echo "find failed: $1" >&2; exit 3; }
find / -xdev \( -path /proc -o -path /sys \) -prune -o \( \
    -name profile.yaml -o -name preferences.yaml -o -name master.yaml \
    -o -name original.pdf -o -name import.local.yaml -o -name resume.tex \
    -o -name ".teky-save-*.tmp" -o -name google_client.json -o -name "client_secret*.json" \
    -o -name .env -o \( -name ".env.*" ! -name .env.example \) \
  \) -print || fail names
find / -xdev \( -path /proc -o -path /sys \) -prune -o -type d -name secrets ! -empty -print \
  || fail secrets
for d in /app /data /home; do
  if [ -d "$d" ]; then
    find "$d" -xdev -type f -path "*/var/*" ! -path "*/node_modules/*" ! -path "*/site-packages/*" \
      || fail "$d"
  fi
done
'

status=0
for image in "$@"; do
  # A failed probe fails the check rather than passing it with an empty list.
  if ! found=$(docker run --rm --network none --user 0 --entrypoint sh "$image" -c "$probe"); then
    echo "$image: could not check its files" >&2
    status=1
    continue
  fi
  if [[ -n "$found" ]]; then
    echo "$image contains personal or local files:" >&2
    echo "$found" >&2
    status=1
  else
    echo "$image: no personal or local files"
  fi
done
exit $status
