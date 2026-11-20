#!/usr/bin/env bash
# Practice fills of real job forms. Dry run is forced here, whatever .env says, so nothing
# started from this script can submit. --remote runs them on the practice harness instead
# (scripts/harness.sh in the Mac mini's VM) and copies its var/practice back here.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
usage: scripts/practice.sh pick|run [--n N] | prepare [--after-fix] <app-id>... | report | capture <app-id>
       scripts/practice.sh --remote run [--n N] [--recheck <app-id>]...
EOF
  exit 2
}

cd "$(dirname "$0")/.."

if [[ ${1:-} == --remote ]]; then
  shift
  [[ ${1:-} == run ]] || usage
  # The arguments go into a remote command line, so only plain words get through.
  for arg in "$@"; do [[ $arg =~ ^[A-Za-z0-9-]+$ ]] || usage; done
  host=${TEKY_HARNESS_SSH:-teky-harness}
  # Lima's own ssh, not `colima ssh`, which first enters the Mac's home folder shared into the VM
  # and hangs with it when that share does.
  in_vm() { ssh -o ServerAliveInterval=60 "$host" "ssh -F \$HOME/.colima/_lima/colima/ssh.config lima-colima '$1'"; }
  status=0
  in_vm "teky-practice/scripts/harness.sh $*" || status=$?
  mkdir -p var/practice
  if in_vm 'cd teky-practice/var/practice && tar -cz .' | tar -xz -C var/practice; then
    echo "practice: copied the harness's var/practice here"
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
