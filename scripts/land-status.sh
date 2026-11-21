#!/usr/bin/env bash
# Reads back what scripts/land.sh left in its ledger: failed, interrupted and running lands,
# commits nobody has landed, whether main is red, and tests that keep flaking. Read-only apart
# from --dismiss and the hooks' record of what each session has been shown.
set -uo pipefail

usage() {
  cat <<'EOF'
usage: scripts/land-status.sh [--brief | --json | --dismiss BRANCH | --hook EVENT]

  (no args)          everything, as text
  --brief            one line per problem; nothing when all is well
  --json             the same as JSON
  --dismiss BRANCH   forget that branch's ledger entry (an abandoned failure, say)
  --hook EVENT       for a Claude Code hook (SessionStart, UserPromptSubmit or PostToolUse):
                     reads the hook's JSON on stdin, prints hookSpecificOutput JSON when there's
                     something new to say, always exits 0

Exits 1 when anything needs looking at: a failed or interrupted land, red main, committed work
not landed, or a test that flaked twice. Main's health is cached 10 minutes.

  TEKY_LAND_DIR      the ledger (default ~/.cache/teky/land)
EOF
}

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
dir=${TEKY_LAND_DIR:-$HOME/.cache/teky/land}
export LAND_DIR=$dir

# A hook must never block or slow every tool call: PostToolUse with nothing new returns from
# here without leaving bash, past one tail.
hook() {
  local event=$1 input id last seen=""
  input=$(cat)
  # A subagent's calls carry the parent's session_id; showing them there would mark them seen
  # for the main thread, which never sees them.
  [[ $input =~ \"agent_id\"[[:space:]]*:[[:space:]]*\"[^\"] ]] && return 0
  [[ $input =~ \"session_id\"[[:space:]]*:[[:space:]]*\"([A-Za-z0-9._-]+)\" ]] || return 0
  id=${BASH_REMATCH[1]}
  [[ -d $dir && -r $dir/events ]] || return 0
  last=$(tail -n 1 "$dir/events" 2>/dev/null) || return 0
  last=${last%% *}
  [[ $last =~ ^[0-9]+$ ]] || return 0
  if [[ $event == PostToolUse && -r $dir/seen/$id ]]; then
    read -r seen <"$dir/seen/$id" || true
    [[ $seen =~ ^[0-9]+$ ]] && ((seen >= last)) && return 0
  fi
  python3 -I "$here/land-status.py" hook "$event" "$id" 2>/dev/null || true
}

case "${1:-}" in
  -h | --help) usage; exit 0 ;;
  "") (($# == 0)) || { usage >&2; exit 2; }; mode=text ;;
  --brief | --json) (($# == 1)) || { usage >&2; exit 2; }; mode=${1#--} ;;
  --dismiss)
    [[ $# == 2 && -n $2 ]] || { usage >&2; exit 2; }
    LAND_BRANCH=$2 exec python3 -I "$here/land-ledger.py" dismiss
    ;;
  --hook)
    case "${2:-}" in
      SessionStart | UserPromptSubmit | PostToolUse) (($# == 2)) && hook "$2" ;;
    esac
    exit 0
    ;;
  *) usage >&2; exit 2 ;;
esac
exec python3 -I "$here/land-status.py" report "$mode"
