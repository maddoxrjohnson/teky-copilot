#!/usr/bin/env bash
# Runs scripts/hosted-stops.sh with a stub ssh that logs its arguments and answers with
# $STUB_OUT on stdout, $STUB_ERR on stderr and exit status $STUB_STATUS.
set -euo pipefail

cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export STUB_LOG="$tmp/calls" PATH="$tmp/bin:$PATH"
unset TEKY_DEPLOY_SSH PROMOTE_SSH
export TEKY_PROMOTE_CONFIG="$tmp/promote.env"
cat >"$TEKY_PROMOTE_CONFIG" <<CONFIG
# PROMOTE_SSH=commented@out.example.com
touch $tmp/pwned
PATH=$tmp/elsewhere
export PROMOTE_SSH="deploy@server.example.com"
\$(touch $tmp/pwned3)
CONFIG

mkdir -p "$tmp/bin"
cat >"$tmp/bin/ssh" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$STUB_LOG"
printf '%s' "${STUB_OUT:-}"
printf '%s' "${STUB_ERR:-}" >&2
exit "${STUB_STATUS:-0}"
STUB
chmod +x "$tmp/bin/ssh"

fail() {
  echo "FAIL: $*" >&2
  echo "--- stdout:" >&2
  cat "$tmp/out" >&2
  exit 1
}
run() {
  status=0
  : >"$STUB_LOG"
  scripts/hosted-stops.sh "$@" >"$tmp/out" 2>"$tmp/err" || status=$?
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  [[ $(cat "$tmp/out") == "$2" ]] || fail "stdout should be '$2'"
}

for bad in "" nobody "quinn; rm -rf ~" "quinn extra"; do
  # shellcheck disable=SC2086
  run $bad
  expect 2 ""
  [[ ! -s $STUB_LOG ]] || fail "'$bad' reached ssh"
done

STUB_OUT='{"profile": true, "apps": 0, "clusters": []}' run quinn
expect 0 '{"profile": true, "apps": 0, "clusters": []}'
[[ $(cat "$STUB_LOG") == "-o BatchMode=yes -o ConnectTimeout=15 -- deploy@server.example.com cd ~/teky && timeout 60 docker compose -p teky-prod --env-file deploy/.env -f compose.prod.yaml exec -T api teky practice report --real --json" ]] ||
  fail "quinn's remote command: $(cat "$STUB_LOG")"
[[ ! -e $tmp/pwned && ! -e $tmp/pwned3 ]] || fail "a line of the config ran"

STUB_OUT='{}' TEKY_DEPLOY_SSH=other-host run maddox
expect 0 '{}'
[[ $(cat "$STUB_LOG") == "-o BatchMode=yes -o ConnectTimeout=15 -- other-host cd ~/teky-maddox && timeout 60 docker compose -p teky-maddox --env-file deploy/.env -f compose.prod.yaml exec -T api teky practice report --real --json" ]] ||
  fail "maddox's remote command: $(cat "$STUB_LOG")"

for host in "-oProxyCommand=touch $tmp/pwned2" "deploy@host;id" "a b"; do
  TEKY_DEPLOY_SSH=$host run quinn
  expect 2 ""
  [[ ! -s $STUB_LOG && ! -e $tmp/pwned2 ]] || fail "host '$host' reached ssh"
  grep -q "isn't an ssh host" "$tmp/err" || fail "should say '$host' isn't a host"
done
echo "PROMOTE_SSH='-oProxyCommand=touch $tmp/pwned2'" >"$tmp/bad.env"
TEKY_PROMOTE_CONFIG="$tmp/bad.env" run quinn
expect 2 ""
[[ ! -s $STUB_LOG ]] || fail "a bad host in the config reached ssh"

TEKY_PROMOTE_CONFIG="$tmp/missing.env" run quinn
expect 2 ""
[[ ! -s $STUB_LOG ]] || fail "no host set, yet ssh ran"
grep -q "PROMOTE_SSH" "$tmp/err" || fail "should say where the host is set"

STUB_STATUS=2 STUB_ERR='teky: error: unrecognized arguments: --real --json' run quinn
expect 3 '{"error":"not_on_live"}'

STUB_STATUS=255 STUB_ERR='ssh: connect to host: timed out' run quinn
expect 255 ""
grep -q "timed out" "$tmp/err" || fail "ssh's error should reach stderr"

echo "hosted-stops: all passed"
