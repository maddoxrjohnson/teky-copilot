#!/usr/bin/env bash
# Runs scripts/soak-check.py in a clone of a throwaway origin, with a stub ssh that answers from
# files in $FIX: journal (the second Teky's update journal), saved (the error lines its updater
# saved), logs-api and logs-worker (docker logs), ps (docker ps), deployed (what its checkout
# runs), inspect (docker inspect of its containers: name, StartedAt, RestartCount), onboarded (the
# files found in Quinn's /data, one per line; onboard-fail makes the check fail) and busy-exit and busy-out (Quinn's teky busy), and a stub promote-live.sh that only logs
# its arguments.
set -euo pipefail

unset $(git rev-parse --local-env-vars)
cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.com
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.com
export GIT_AUTHOR_DATE=2026-11-15T00:00:00Z GIT_COMMITTER_DATE=2026-11-15T00:00:00Z
export TEKY_PROMOTE_CONFIG="$tmp/config" STUB_LOG="$tmp/calls" FIX="$tmp/fix"
export PATH="$tmp/bin:$PATH" HOME="$tmp/home"

mkdir -p "$tmp/bin" "$FIX" "$tmp/lanes"
cat >"$tmp/bin/ssh" <<'EOF'
#!/usr/bin/env bash
echo "ssh $*" >>"$STUB_LOG"
[[ ! -f $FIX/down ]] || exit 255
case "${*: -1}" in
  *journalctl*) cat "$FIX/journal" ;;
  *TEKY_PROFILE_PATH*)
    [[ ! -f $FIX/onboard-fail ]] || exit 1
    cat "$FIX/onboarded"
    ;;
  cat\ *deployed) cat "$FIX/deployed" ;;
  find\ *) cat "$FIX/saved" 2>/dev/null || true ;;
  *"docker logs"*-api-1*) cat "$FIX/logs-api" 2>/dev/null || true ;;
  *"docker logs"*-worker-1*) cat "$FIX/logs-worker" 2>/dev/null || true ;;
  *"docker inspect"*) cat "$FIX/inspect" 2>/dev/null || true ;;
  *"docker ps"*) cat "$FIX/ps" ;;
  *"teky busy"*)
    cat "$FIX/busy-out" 2>/dev/null || true
    exit "$(cat "$FIX/busy-exit" 2>/dev/null || echo 0)"
    ;;
  *) exit 1 ;;
esac
EOF
chmod +x "$tmp/bin/ssh"
printf 'PROMOTE_SSH=deploy@server.invalid\nPROMOTE_PROJECT=teky-second\n' >"$tmp/config"

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" "$tmp/err" >&2
  exit 1
}

dev=$tmp/dev
git init -q --bare -b main "$tmp/origin.git"
git init -q -b main "$dev"
git -C "$dev" remote add origin "file://$tmp/origin.git"
mkdir -p "$dev/scripts" "$dev/backend/migrations/versions"
cp "$src/scripts/soak-check.py" "$dev/scripts/"
cat >"$dev/scripts/promote-live.sh" <<'EOF'
#!/usr/bin/env bash
echo "promote-live $*" >>"$STUB_LOG"
EOF
chmod +x "$dev/scripts/promote-live.sh"
# commit <message> [file]: writes the message to the file (app.txt by default).
commit() {
  echo "$1" >"$dev/${2:-app.txt}"
  git -C "$dev" add -A
  git -C "$dev" commit -q -m "$1"
  git -C "$dev" rev-parse HEAD
}
c1=$(commit one)
git -C "$dev" push -q origin "$c1:refs/heads/live"
c2=$(commit two)
c3=$(commit "add a column" backend/migrations/versions/0002_column.py)
c4=$(commit four)
c5=$(commit "default TEKY_APPLY_DRY_RUN off")
git -C "$dev" push -q origin HEAD:main
# Deployed before c1 and since gone; the journal still names it.
c0=0123456789abcdef0123456789abcdef01234567

now=2026-11-24T12:00:00Z
now_s=$(date -u -d "$now" +%s)
# at <hours before now>: the time then, in the journal's style (the server's zone).
at() { TZ=Europe/Berlin date -d "@$((now_s - $1 * 3600))" +%Y-%m-%dT%H:%M:%S%:z; }
# updated <hours before now> <old> <new> [hours it took to start]: an update's starting and
# updated lines.
updated() {
  echo "$(at "$(($1 + ${4:-0}))") vmi1 auto-update.sh[$1]: update: starting ${3:0:7}"
  echo "$(at "$1") vmi1 auto-update.sh[$1]: update: ${2:0:7} -> ${3:0:7}: updated"
}
# updated_min <minutes before now> <old> <new>: an update that came up that many minutes ago.
updated_min() {
  echo "$(TZ=Europe/Berlin date -d "@$((now_s - $1 * 60))" +%Y-%m-%dT%H:%M:%S%:z) vmi1 auto-update.sh[1]: update: ${2:0:7} -> ${3:0:7}: updated"
}
stamp() { date -u -d "@$((now_s - $1 * 3600))" +%Y-%m-%dT%H:%M:%S.000000000Z; }
stamp_min() { date -u -d "@$((now_s - $1 * 60))" +%Y-%m-%dT%H:%M:%S.000000000Z; }
# error <hours before now> <event> [level]: a log line as the backend writes it, with docker logs
# --timestamps' prefix.
error() {
  echo "$(stamp "$1") {\"event\": \"$2\", \"level\": \"${3:-error}\", \"timestamp\": \"$(stamp "$1")\"}"
}
# A recheck line the way a lane ledger has one (made-up values).
recheck() {
  echo "{\"ts\": \"$(date -u -d "@$((now_s - $1 * 3600))" +%Y-%m-%dT%H:%M:%SZ)\", \"action\": \"recheck\", \"item\": null, \"land\": null, \"outcome\": \"$2\", \"metric_before\": 2, \"metric_after\": $3, \"tokens\": 1958, \"agents\": 2}"
}

reset() {
  rm -f "$FIX"/* "$tmp/lanes"/*
  {
    updated 100 "$c0" "$c1"
    echo "$(at 51) vmi1 auto-update.sh[1]: update: building ${c2:0:7}"
    updated 50 "$c1" "$c2"
    echo "$(at 49) vmi1 auto-update.sh[1]: update: ${c2:0:7} is current"
  } >"$FIX/journal"
  echo "$c2" >"$FIX/deployed"
  echo profile >"$FIX/onboarded"
  echo "/teky-second-web-1 $(stamp 48) 0" >"$FIX/inspect"
  printf 'teky-second-web-1\trunning\tUp 2 days (healthy)\nteky-second-worker-1\trunning\tUp 2 days\nteky-second-migrate-1\texited\tExited (0) 2 days ago\n' >"$FIX/ps"
  echo 'INFO:     Application startup complete.' >"$FIX/logs-api"
  error 1 jobs.slow info >"$FIX/logs-worker"
  {
    recheck 90 rechecked 3
    recheck 110 rechecked 0
  } >"$tmp/lanes/sources.jsonl"
}
run() {
  : >"$STUB_LOG"
  status=0
  "$dev/scripts/soak-check.py" --now "$now" --lanes "$tmp/lanes" "$@" >"$tmp/out" 2>"$tmp/err" || status=$?
}
field() { python3 -c 'import json, sys; print(eval(sys.argv[2], {}, json.load(open(sys.argv[1]))))' "$tmp/out" "$1"; }
expect() {
  [[ $status == 0 ]] || fail "exit status $status"
  [[ $(field verdict) == "$1" ]] || fail "verdict $(field verdict), expected $1"
  [[ $(field sha) == "$2" ]] || fail "sha $(field sha), expected $2"
}
says() { grep -q "$1" "$tmp/out" || fail "verdict doesn't say '$1'"; }
not_promoted() { ! grep -q promote-live "$STUB_LOG" || fail "promote-live.sh shouldn't have run"; }

echo "promote"
reset
run
expect promote "$c2"
[[ $(field mode) == soak ]] || fail "mode is $(field mode), expected soak"
[[ $(field live) == "$c1" && $(field deployed_at) == 2026-11-22T10:00:00Z ]] || fail "live or deployed_at is wrong"
grep -q "sudo journalctl -u teky-update@teky-second.service --since -14d --no-pager -o short-iso" "$STUB_LOG" ||
  fail "the journal wasn't read"
grep -q "docker logs --timestamps --since 2026-11-20T10:00:00Z teky-second-api-1" "$STUB_LOG" ||
  fail "the api's logs weren't read from 48 h before the deploy"
grep -q "find .local/state/teky-update/teky-second/errors .*-newermt 2026-11-20T10:00:00Z" "$STUB_LOG" ||
  fail "the saved error lines weren't read"
grep -q "cd ~/teky && timeout 60 docker compose -p teky-prod --env-file deploy/.env -f compose.prod.yaml exec -T api teky busy" "$STUB_LOG" ||
  fail "Quinn's Teky wasn't asked whether it's busy"
not_promoted

echo "--promote runs promote-live.sh --soaked"
run --promote
expect promote "$c2"
grep -qx "promote-live --soaked $c2" "$STUB_LOG" || fail "promote-live.sh wasn't run with --soaked $c2"
grep -Eqx "[0-9T:-]+Z $c2 $c1" "$tmp/home/.cache/teky/soak/promotes" || fail "the promote wasn't recorded for the digest"

# pre <minutes up> [commit]: Quinn hasn't onboarded; the second Teky came up on the commit (c5,
# which is risky, by default) that many minutes ago.
pre() {
  reset
  : >"$FIX/onboarded"
  echo "${2:-$c5}" >"$FIX/deployed"
  {
    updated 100 "$c0" "$c1"
    updated_min "$1" "$c1" "${2:-$c5}"
  } >"$FIX/journal"
}

echo "before Quinn onboards, what the second Teky runs goes after 10 minutes, risky or not, errors or not"
pre 20
error 1 jobs.boom >"$FIX/logs-api"
recheck 10 rechecked 0 >>"$tmp/lanes/sources.jsonl"
run --promote
expect promote "$c5"
[[ $(field mode) == pre-onboarding ]] || fail "mode is $(field mode), expected pre-onboarding"
says "hasn't onboarded"
[[ $(field '[r["sha"] for r in risky]') == "['$c3', '$c5']" ]] || fail "risky should still be listed: $(field risky)"
grep -qx "promote-live --soaked $c5" "$STUB_LOG" || fail "promote-live.sh wasn't run with --soaked $c5"
grep -Eqx "[0-9T:-]+Z $c5 $c1" "$tmp/home/.cache/teky/soak/promotes" || fail "the promote wasn't recorded for the digest"
grep -q "cat .local/state/teky-update/teky-second/deployed" "$STUB_LOG" || fail "what the checkout runs wasn't read"
grep -q "exec -T api sh -c" "$STUB_LOG" || fail "the onboarding check should run in the live api container"

echo "up for less than 10 minutes holds"
pre 3
run --promote
expect hold "$c5"
says "10 min"
not_promoted

echo "an unhealthy container holds before onboarding"
pre 20
printf 'teky-second-api-1\trunning\tUp 2 days (unhealthy)\n' >>"$FIX/ps"
run --promote
expect hold "$c5"
says "teky-second-api-1: Up 2 days (unhealthy)"
not_promoted

echo "Quinn busy holds before onboarding"
pre 20
echo 3 >"$FIX/busy-exit"
echo "submitting application x" >"$FIX/busy-out"
run --promote
expect hold "$c5"
says "Quinn's Teky is busy: submitting application x"
not_promoted

echo "what the checkout runs must be the newest deploy"
pre 20
echo "$c4" >"$FIX/deployed"
run --promote
expect hold "$c5"
says "checkout runs"
not_promoted

echo "nothing to promote when the second Teky runs what live runs"
pre 20 "$c1"
run --promote
expect nothing None
[[ $(field mode) == pre-onboarding ]] || fail "mode is $(field mode), expected pre-onboarding"
not_promoted

echo "any one of the three files means onboarded: the soak rules"
for file in profile preferences resume; do
  pre 20
  echo "$file" >"$FIX/onboarded"
  run --promote
  expect nothing None
  [[ $(field mode) == soak ]] || fail "$file: mode is $(field mode), expected soak"
  not_promoted
done

echo "a failed onboarding check falls back to the soak rules, with a note"
reset
touch "$FIX/onboard-fail"
run --promote
expect promote "$c2"
[[ $(field mode) == soak ]] || fail "mode is $(field mode), expected soak"
says "couldn't tell whether Quinn has onboarded"
pre 20
touch "$FIX/onboard-fail"
run --promote
expect nothing None
not_promoted

echo "a container started in the last 10 minutes, or restarted since the deploy, holds before onboarding"
pre 20
echo "/teky-second-web-1 $(stamp_min 5) 0" >"$FIX/inspect"
run --promote
expect hold "$c5"
says "teky-second-web-1 was started"
not_promoted
pre 20
printf '/teky-second-web-1 %s 0\n/teky-second-worker-1 %s 2\n' "$(stamp 48)" "$(stamp_min 15)" >"$FIX/inspect"
run --promote
expect hold "$c5"
says "teky-second-worker-1 has restarted 2 times since the deploy"
not_promoted
# A container the deploy didn't recreate keeps restarts from before it.
pre 20
printf '/teky-second-web-1 %s 0\n/teky-second-cloudflared-1 %s 3\n' "$(stamp 48)" "$(stamp 48)" >"$FIX/inspect"
run
expect promote "$c5"
pre 20
printf '/teky-second-web-1 %s 0\n' "$(stamp 48)" >"$FIX/inspect"
run --promote
expect promote "$c5"

echo "a deploy that isn't on main and ahead of live holds before onboarding"
git -C "$dev" checkout -q -b offmain "$c1"
c6=$(commit "never on main")
git -C "$dev" checkout -q main
pre 20 "$c6"
run --promote
expect hold "$c6"
says "isn't on main and ahead of live"
not_promoted

echo "the onboarding check, run against temp dirs"
data=$tmp/onboard
# onboard_run [env VAR=value ...]: runs the check's script with the data root and mounts changed.
onboard_run() {
  python3 -I -c 'import importlib.util, sys
spec = importlib.util.spec_from_file_location("soak", sys.argv[1])
soak = importlib.util.module_from_spec(spec)
spec.loader.exec_module(soak)
print(soak.onboarding_script(mounts=sys.argv[2], data=sys.argv[3]))' "$dev/scripts/soak-check.py" "$tmp/mounts" "$data" >"$tmp/onboard.sh"
  onboard_status=0
  onboard_out=$(env -u TEKY_PROFILE_PATH -u TEKY_PREFERENCES_PATH -u TEKY_RESUME_PATH "$@" sh -c "$(cat "$tmp/onboard.sh")") || onboard_status=$?
}
onboard_env() {
  echo "TEKY_PROFILE_PATH=$data/profile.yaml TEKY_PREFERENCES_PATH=$data/preferences.yaml TEKY_RESUME_PATH=$data/resume/master.yaml"
}
onboard_expect() {
  [[ $onboard_status == "$1" && $onboard_out == "$2" ]] ||
    fail "onboarding check: exit $onboard_status, '$onboard_out'; expected exit $1, '$2'"
}
rm -rf "$data"
mkdir -p "$data/resume"
echo "x /dev/sda1 $data ext4 rw 0 0" >"$tmp/mounts"
# shellcheck disable=SC2046
onboard_run $(onboard_env)
onboard_expect 0 ""
touch "$data/resume/.keep"
onboard_run $(onboard_env)
onboard_expect 0 "resume"
rm "$data/resume/.keep"
mkdir -p "$data/resume/old"
touch "$data/resume/old/a.yaml"
onboard_run $(onboard_env)
onboard_expect 0 "resume"
rm -r "$data/resume/old"
touch "$data/profile.yaml"
onboard_run $(onboard_env)
onboard_expect 0 "profile"
touch "$data/preferences.yaml"
onboard_run $(onboard_env)
onboard_expect 0 "$(printf 'profile\npreferences')"
rm -r "$data/resume"
onboard_run $(onboard_env)
onboard_expect 3 ""
mkdir "$data/resume"
echo "x /dev/sda1 /elsewhere ext4 rw 0 0" >"$tmp/mounts"
onboard_run $(onboard_env)
onboard_expect 3 ""
echo "x /dev/sda1 $data ext4 rw 0 0" >"$tmp/mounts"
onboard_run TEKY_PROFILE_PATH="$data/profile.yaml" TEKY_PREFERENCES_PATH="$data/preferences.yaml"
onboard_expect 3 ""
onboard_run TEKY_PROFILE_PATH= TEKY_PREFERENCES_PATH="$data/preferences.yaml" TEKY_RESUME_PATH="$data/resume/master.yaml"
onboard_expect 3 ""
mkdir -p "$tmp/elsewhere/resume"
onboard_run TEKY_PROFILE_PATH="$data/profile.yaml" TEKY_PREFERENCES_PATH="$data/preferences.yaml" TEKY_RESUME_PATH="$tmp/elsewhere/resume/master.yaml"
onboard_expect 3 ""

echo "too young"
reset
{
  updated 100 "$c0" "$c1"
  updated 47 "$c1" "$c2"
} >"$FIX/journal"
run --promote
expect nothing None
says "has run 48 h"
not_promoted
reset
run --hours 60
expect nothing None

echo "a risky commit stops the candidate at the newest soaked one before it"
{
  updated 100 "$c0" "$c1"
  updated 60 "$c1" "$c2"
  updated 55 "$c2" "$c3"
  updated 50 "$c3" "$c5"
} >"$FIX/journal"
run
expect promote "$c2"
[[ $(field '[(r["sha"], r["why"]) for r in risky]') == "[('$c3', 'migration'), ('$c5', 'submit/dry-run')]" ]] ||
  fail "risky should list the migration and the dry-run commit: $(field risky)"
says "add a column"

echo "risky only: nothing"
{
  updated 100 "$c0" "$c1"
  updated 55 "$c1" "$c3"
  updated 50 "$c3" "$c4"
} >"$FIX/journal"
run --promote
expect nothing None
[[ $(field '[r["sha"] for r in risky]') == "['$c3']" ]] || fail "risky should list $c3"
not_promoted

echo "a new error event holds"
reset
{
  error 70 jobs.old_failure
  error 1 jobs.boom
  error 2 jobs.boom
} >"$FIX/logs-api"
run --promote
expect hold "$c2"
[[ $(field 'new_errors') == "{'jobs.boom': {'count': 2, 'first': '2026-11-24T10:00:00Z'}}" ]] ||
  fail "new_errors is wrong: $(field new_errors)"
says "new error events"
not_promoted

echo "an error event seen before the deploy doesn't hold, from the saved lines too"
error 60 jobs.boom >"$FIX/saved"
run
expect promote "$c2"
grep -q "docker logs --timestamps --since 2026-11-20T10:00:00Z teky-second-api-1" "$STUB_LOG" ||
  fail "the api's logs weren't read with their timestamps"

echo "saved lines from before the baseline don't count as seen"
error 99 jobs.boom >"$FIX/saved"
run
expect hold "$c2"

echo "the deploy starts at its starting line: an error while it came up is after it"
reset
{
  updated 100 "$c0" "$c1"
  updated 50 "$c1" "$c2" 2
} >"$FIX/journal"
error 51 jobs.during_start >"$FIX/logs-api"
run
expect hold "$c2"
[[ $(field 'list(new_errors)') == "['jobs.during_start']" ]] || fail "new_errors is wrong: $(field new_errors)"
[[ $(field deployed_at) == 2026-11-22T10:00:00Z ]] || fail "deployed_at should still be when it came up"

echo "plain-text crashes count as events"
reset
printf '%s Traceback (most recent call last):\n%s   File "x.py", line 1\n' "$(stamp 3)" "$(stamp 3)" >"$FIX/logs-api"
printf '%s 09:00:00:   1.23s ! 4f2a9c:prepare_application failed, ValueError: bad x\n' "$(stamp 2)" >"$FIX/logs-worker"
printf '%s 09:00:00:   1.23s ! 77aa01:prepare_application failed, ValueError: bad y\n' "$(stamp 60)" >>"$FIX/logs-worker"
printf '%s ERROR:    Exception in ASGI application\n' "$(stamp 1)" >>"$FIX/logs-worker"
run
expect hold "$c2"
[[ $(field 'sorted(new_errors)') == "['plaintext:Exception in ASGI application', 'plaintext:Traceback (most recent call last):']" ]] ||
  fail "new_errors is wrong (the arq failure was seen before the deploy): $(field new_errors)"

echo "an unhealthy or stopped container holds"
reset
printf 'teky-second-api-1\trunning\tUp 2 days (unhealthy)\n' >>"$FIX/ps"
run
expect hold "$c2"
says "teky-second-api-1: Up 2 days (unhealthy)"
reset
printf 'teky-second-worker-1\texited\tExited (1) 3 hours ago\n' >"$FIX/ps"
run
expect hold "$c2"

echo "Quinn busy holds"
reset
echo 3 >"$FIX/busy-exit"
echo "submitting application x" >"$FIX/busy-out"
run --promote
expect hold "$c2"
says "Quinn's Teky is busy: submitting application x"
not_promoted

echo "a failed recheck since live was deployed holds, whatever its sha"
reset
recheck 90 rechecked 0 >>"$tmp/lanes/sources.jsonl"
run
expect hold "$c2"
says "failed recheck"
reset
recheck 80 harness_failed 4 >>"$tmp/lanes/access.jsonl"
run
expect hold "$c2"
reset
recheck 101 rechecked 0 >>"$tmp/lanes/access.jsonl"
run
expect promote "$c2"

echo "with live's deploy gone from the journal, live's commit date is the line"
sed -i "/${c1:0:7}: updated\|starting ${c1:0:7}/d" "$FIX/journal"
run
expect hold "$c2"

echo "a missing lanes dir is an error"
reset
rm -rf "$tmp/lanes"
run
[[ $status == 2 ]] || fail "exit status $status, expected 2"
mkdir -p "$tmp/lanes"

echo "the unit is named after the checkout dir"
reset
printf 'PROMOTE_DIR=teky-checkout\n' >>"$tmp/config"
run
grep -q "journalctl -u teky-update@teky-checkout.service" "$STUB_LOG" || fail "the unit should be teky-update@teky-checkout"
grep -q "find .local/state/teky-update/teky-second/errors" "$STUB_LOG" || fail "the state dir stays the project's"
sed -i '/PROMOTE_DIR/d' "$tmp/config"

echo "ssh failing is an error, not a verdict"
reset
touch "$FIX/down"
rm -f "$tmp/home/.cache/teky/soak/promotes"
run --promote
[[ $status == 2 ]] || fail "exit status $status, expected 2"
grep -q "soak-check: ssh" "$tmp/err" || fail "the error should say ssh failed"
not_promoted
[[ ! -e $tmp/home/.cache/teky/soak/promotes ]] || fail "nothing was promoted, so nothing should be recorded"

echo "what counts as risky"
git -C "$dev" checkout -q -b side "$c1"
# risky <file> <before> <after> <why>: a commit changing file from before to after counts as why.
risky() {
  mkdir -p "$(dirname "$dev/$1")"
  printf '%s\n' "$2" >"$dev/$1"
  git -C "$dev" add -A
  git -C "$dev" commit -q -m "before"
  printf '%s\n' "$3" >"$dev/$1"
  git -C "$dev" add -A
  git -C "$dev" commit -q -m "after"
  got=$(python3 -I -c 'import importlib.util, sys
spec = importlib.util.spec_from_file_location("soak", sys.argv[1])
soak = importlib.util.module_from_spec(spec)
spec.loader.exec_module(soak)
print(", ".join(soak.risky_reasons("HEAD")))' "$dev/scripts/soak-check.py")
  [[ $got == "$4" ]] || fail "$1: '$2' -> '$3' counts as '$got', expected '$4'"
}
b=backend/src/teky
risky $b/http.py 'DOMAINS = ("linkedin.com", "indeed.com")' 'DOMAINS = ("indeed.com",)' "blocked hosts"
risky $b/network/fetch.py 'x = 1' 'x = 2' "blocked hosts"
risky $b/ats/base.py 'x = 1' 'x = 2' "blocked hosts"
risky $b/jobs/fetchers.py '    if is_blocked_host(host):' '    pass' "blocked hosts"
risky extension/src/page/fill.ts 'if (isPlatform(url)) return;' 'return;' "blocked hosts"
risky $b/services/applying/target.py 'live=False' 'live=True' "submit/dry-run"
risky $b/services/other.py 'submit_live = False' 'submit_live = True' "submit/dry-run"
risky $b/worker/applications.py 'x = 1' 'x = 2' "submit/dry-run"
risky $b/api/routes/reviews.py 'x = 1' 'x = 2' "submit/dry-run"
risky $b/api/app.py 'app.add_middleware(AccessGuard)' '' "auth/Access"
risky compose.prod.yaml 'TEKY_ACCESS_REQUIRED: "true"' 'TEKY_ACCESS_REQUIRED: "false"' "auth/Access"
risky $b/services/security_codes.py 'x = 1' 'x = 2' "ATS account sync"
risky $b/ingest/senders.py 'x = 1' 'x = 2' "ATS account sync"
risky $b/services/jobs.py 'title = row.title' 'title = row.title.strip()' ""

echo "soak-check: all passed"
