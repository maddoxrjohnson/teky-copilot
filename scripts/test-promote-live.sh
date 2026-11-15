#!/usr/bin/env bash
# Runs scripts/promote-live.sh in a throwaway clone of a throwaway origin, with a stub ssh that
# answers with $STUB_RUNNING as what the second Teky runs.
set -euo pipefail

cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
export TEKY_PROMOTE_CONFIG="$tmp/config" STUB_LOG="$tmp/calls"
export PATH="$tmp/bin:$PATH"

mkdir -p "$tmp/bin"
cat >"$tmp/bin/ssh" <<'EOF'
#!/usr/bin/env bash
echo "ssh $*" >>"$STUB_LOG"
[[ -n ${STUB_RUNNING:-} ]] || exit 255
echo "$STUB_RUNNING"
EOF
chmod +x "$tmp/bin/ssh"
printf 'PROMOTE_SSH=deploy@server.invalid\nPROMOTE_PROJECT=teky-second\n' >"$tmp/config"

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" >&2
  exit 1
}
dev=$tmp/dev
git init -q --bare -b main "$tmp/origin.git"
git init -q -b main "$dev"
git -C "$dev" remote add origin "file://$tmp/origin.git"
mkdir -p "$dev/scripts"
cp "$src/scripts/promote-live.sh" "$dev/scripts/"
commit() {
  echo "$1" >"$dev/app.txt"
  git -C "$dev" add -A
  git -C "$dev" commit -q -m "$1"
  git -C "$dev" rev-parse HEAD
}
run() {
  status=0
  STUB_RUNNING=${running:-} "$dev/scripts/promote-live.sh" "$@" >"$tmp/out" 2>&1 || status=$?
}
expect() {
  [[ $status == "$1" ]] || fail "exit status $status, expected $1"
  grep -q "$2" "$tmp/out" || fail "output doesn't say '$2'"
}
live_is() { [[ $(git -C "$dev" ls-remote origin refs/heads/live | cut -f1) == "$1" ]] || fail "live should be $1"; }

c1=$(commit one)
git -C "$dev" push -q origin HEAD:main
c2=$(commit two)
git -C "$dev" push -q origin HEAD:main

echo "no live branch yet"
running=$c2 run "$c2"
expect 1 "does live exist yet"
git -C "$dev" push -q origin "$c1:refs/heads/live"

echo "settings are required"
mv "$tmp/config" "$tmp/config.saved"
running=$c2 run "$c2"
expect 1 "set PROMOTE_SSH and PROMOTE_PROJECT"
mv "$tmp/config.saved" "$tmp/config"

echo "a commit the second Teky isn't running is refused"
running=$c1 run "$c2"
expect 1 "runs ${c1:0:7}, not"
live_is "$c1"
running="" run "$c2"
expect 1 "couldn't read what teky-second runs"
grep -q "ssh -o BatchMode=yes deploy@server.invalid cat .local/state/teky-update/teky-second/deployed" "$STUB_LOG" ||
  fail "ssh wasn't asked for the second stack's deployed file"
live_is "$c1"

echo "a commit that isn't on main is refused"
c3=$(commit three)
running=$c3 run "$c3"
expect 1 "isn't on main"
live_is "$c1"
git -C "$dev" reset -q --hard "$c2"

echo "promote, by short sha"
running=$c2 run "${c2:0:10}"
expect 0 "live is now ${c2:0:7}"
live_is "$c2"
running=$c2 run "$c2"
expect 0 "already live"

echo "live never moves backwards"
running=$c1 run "$c1"
expect 1 "doesn't come after live"
live_is "$c2"

echo "promote-live: all passed"
