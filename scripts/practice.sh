#!/usr/bin/env bash
# Practice fills of real job forms. Dry run is forced here, whatever .env says, so nothing
# started from this script can submit. --remote runs them on the practice harness instead
# (scripts/harness.sh in the Mac mini's VM) and copies its var/practice back here; --persona quinn
# uses Quinn's checkout there and copies to var/practice-quinn.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
usage: scripts/practice.sh pick|run [--n N] | prepare [--after-fix] <app-id>... | report | capture <app-id>
       scripts/practice.sh --remote [--persona quinn] run [--n N] [--recheck <app-id>]...
       scripts/practice.sh --remote --persona quinn seed <JOBS_JSON
EOF
  exit 2
}

cd "$(dirname "$0")/.."

if [[ ${1:-} == --remote ]]; then
  shift
  checkout=teky-practice results=var/practice
  if [[ ${1:-} == --persona ]]; then
    [[ ${2:-} == quinn ]] || usage
    checkout=teky-practice-quinn results=var/practice-quinn
    shift 2
  fi
  [[ ${1:-} == run || ($checkout == teky-practice-quinn && "$*" == seed) ]] || usage
  # The arguments go into a remote command line, so only plain words get through.
  for arg in "$@"; do [[ $arg =~ ^[A-Za-z0-9-]+$ ]] || usage; done
  host=${TEKY_HARNESS_SSH:-teky-harness}
  # Lima's own ssh, not `colima ssh`, which first enters the Mac's home folder shared into the VM
  # and hangs with it when that share does.
  in_vm() { ssh -o ServerAliveInterval=60 "$host" "ssh -F \$HOME/.colima/_lima/colima/ssh.config lima-colima '$1'"; }
  # A seed's jobs go over stdin; it leaves no results to copy.
  if [[ $1 == seed ]]; then
    in_vm "$checkout/scripts/harness.sh seed"
    exit
  fi
  status=0
  in_vm "$checkout/scripts/harness.sh $*" || status=$?
  mkdir -p "$results"
  if in_vm "cd $checkout/var/practice && tar -cz ." | tar -xz -C "$results"; then
    echo "practice: copied the harness's var/practice to $results"
  else
    echo "practice: couldn't copy var/practice back from the harness" >&2
    ((status)) || status=1
  fi
  exit "$status"
fi

case "${1:-}" in
  pick | run | prepare | report | capture) ;;
  *) usage ;;
esac

cd backend
export TEKY_APPLY_DRY_RUN=true
# The browser's system libraries, where the worker finds them too.
export LD_LIBRARY_PATH="$HOME/.cache/teky-libs/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
exec uv run teky practice "$@"
