#!/usr/bin/env bash
# Runs scripts/lane-digest.py on made-up ledgers, land events and notes in a temp dir, with stub
# land-status.sh and soak-check.py next to it and a stub ssh on PATH that answers the backup
# host's log tail from $FIX/backups and takes the mailed digest otherwise.
set -euo pipefail

cd "$(dirname "$0")/.."
src=$PWD
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

export HOME="$tmp/home" STUB_LOG="$tmp/calls" FIX="$tmp/fix" TEKY_PROMOTE_CONFIG="$tmp/config"
export PATH="$tmp/bin:$PATH"
mkdir -p "$tmp/bin" "$FIX" "$tmp/dev/scripts" "$tmp/notes/lanes" "$tmp/notes/refine" "$tmp/land" \
  "$HOME/.cache/teky/soak"
cp "$src/scripts/lane-digest.py" "$tmp/dev/scripts/"
cat >"$tmp/dev/scripts/land-status.sh" <<'EOF'
#!/usr/bin/env bash
echo "land-status $* $TEKY_LAND_DIR" >>"$STUB_LOG"
cat "$FIX/status"
exit 1
EOF
cat >"$tmp/dev/scripts/soak-check.py" <<'EOF'
#!/usr/bin/env bash
echo "soak-check $*" >>"$STUB_LOG"
echo "soak-check: ssh exited 255" >&2
cat "$FIX/soak"
EOF
cat >"$tmp/bin/ssh" <<'EOF'
#!/usr/bin/env bash
echo "ssh $*" >>"$STUB_LOG"
if [[ ${*: -1} == *teky-backup-pull.log ]]; then
  [[ -f $FIX/backups ]] || { echo "ssh: connect to host backup.invalid: timed out" >&2; exit 255; }
  cat "$FIX/backups"
  exit 0
fi
cat >"$FIX/mailed"
exit "$(cat "$FIX/ssh-exit" 2>/dev/null || echo 0)"
EOF
chmod +x "$tmp/bin/"* "$tmp/dev/scripts/"*
printf 'PROMOTE_SSH=deploy@server.invalid\nPROMOTE_PROJECT=teky-second\nBACKUP_SSH=me@backup.invalid\n' >"$tmp/config"

fail() {
  echo "FAIL: $*" >&2
  echo "--- output:" >&2
  cat "$tmp/out" "$tmp/err" >&2
  exit 1
}
run() {
  : >"$STUB_LOG"
  status=0
  "$tmp/dev/scripts/lane-digest.py" --date 2026-11-23 --lanes "$tmp/notes/lanes" --land "$tmp/land" "$@" \
    >"$tmp/out" 2>"$tmp/err" || status=$?
}
says() { grep -qF -- "$1" "$tmp/out" || fail "digest doesn't say '$1'"; }

reset() {
  rm -rf "$FIX"/* "$tmp/notes/lanes"/* "$tmp/land"/* "$HOME/.cache/teky/soak"/*
  cat >"$tmp/notes/lanes/alpha.jsonl" <<'EOF'
{"ts": "2026-11-22T23:59:00Z", "action": "new", "outcome": "nothing_fixable", "tokens": 999999, "agents": 9}
{"ts": "2026-11-23T01:00:00Z", "action": "new", "land": "started", "sha": "aaaaaaa1111", "tokens": 1200000, "agents": 10}
{"ts": "2026-11-23T02:00:00Z", "action": "new", "outcome": "nothing_fixable", "tokens": 300000, "agents": 4}
{"ts": "2026-11-23T03:00:00Z", "action": "recheck", "outcome": "rechecked", "metric_before": 0, "metric_after": 1, "tokens": 50000, "agents": 2}
not json
EOF
  cat >"$tmp/notes/lanes/beta.jsonl" <<'EOF'
{"ts": "2026-11-23T05:00:00Z", "action": "dependabot", "tokens": 2000, "agents": 1}
{"ts": "2026-11-23T06:00:00Z", "action": "ask", "tokens": "lots", "agents": [2]}
EOF
  cat >"$tmp/land/events" <<'EOF'
1 2026-11-22T23:00:00Z lane/alpha landed 0000000000000000
2 2026-11-23T01:10:00Z lane/alpha running aaaaaaa1111
3 2026-11-23T01:40:00Z lane/alpha failed aaaaaaa1111
4 2026-11-23T02:00:00Z lane/beta landed bbbbbbb2222
5 2026-11-23T04:00:00Z main landed ccccccc3333
6 2026-11-24T00:00:01Z lane/beta landed ddddddd4444
EOF
  cat >"$tmp/land/lane-alpha.json" <<'EOF'
{"branch": "lane/alpha", "sha": "aaaaaaa1111", "state": "failed", "failed_tests": ["tests/test_x.py::test_y"],
 "attribution": [{"test": "tests/test_x.py::test_y", "label": "new in aaaaaaa"}], "rerun": true,
 "finished": "2026-11-23T01:40:00Z"}
EOF
  cat >"$tmp/land/flakes" <<'EOF'
2026-11-22T06:00:00Z main 1234567 tests/old.py::test_old
2026-11-23T06:00:00Z lane/beta 2345678 tests/test_z.py::test_flaky
EOF
  cat >"$FIX/status" <<'EOF'
{"ok": false, "running": [{"branch": "lane/beta", "sha": "eeeeeee5555"}],
 "failures": [{"branch": "lane/alpha", "sha": "aaaaaaa1111", "reason": "tests"}], "main": {"state": "green"}}
EOF
  cat >"$FIX/soak" <<'EOF'
{"verdict": "nothing", "sha": null, "reasons": ["every soaked commit past live comes at or after a risky one"],
 "risky": [{"sha": "fffffff6666", "subject": "Add a column", "why": "migration"}]}
EOF
  cat >"$tmp/notes/refine/decisions.md" <<'EOF'
# Decisions

## Open
- **[alpha] Which school list?** Options: 1, 2.
  more detail
- **[beta] Bump node?** Rec: no.

## Answered
- **old** answered
EOF
  cat >"$tmp/notes/refine/parked.md" <<'EOF'
- 2026-11-22 alpha: older item
- 2026-11-23 alpha: needs his answer
EOF
  echo "2026-11-23T09:00:00Z 9999999aaaa 8888888bbbb" >"$HOME/.cache/teky/soak/promotes"
  # Runs done 11-22 23:30 ET (11-23 04:30Z: counts), 11-23 16:31 ET, and 11-23 23:30 ET (11-24Z: doesn't).
  cat >"$FIX/backups" <<'EOF'
pull-backups: /x/.incoming-0: verified (checksums)
pull-backups: done 2026-11-22T23:30:00-05:00 status=0
pull-backups: teky-maddox: checksum mismatch
pull-backups: done 2026-11-23T16:31:43-05:00 status=1
something else
pull-backups: /x/.incoming-2: verified (checksums)
pull-backups: done 2026-11-23T23:30:00-05:00 status=0
EOF
}

echo "every source"
reset
run
[[ $status == 0 ]] || fail "exit status $status"
[[ $(head -1 "$tmp/out") == "# Lanes 2026-11-23: 2 landed, 1 failed, 1 parked, 1.55M tokens" ]] ||
  fail "headline is wrong: $(head -1 "$tmp/out")"
says "**Landed (2):** bbbbbbb (beta), ccccccc (main)"
says "**Failed lands (1):** aaaaaaa (alpha): tests/test_x.py::test_y: new in aaaaaaa"
says "**CI reruns:** aaaaaaa (alpha, failed)"
says "**Flakes:** tests/test_z.py::test_flaky (beta)"
says "**Now:** main green; in flight eeeeeee (beta); failed aaaaaaa (alpha): tests"
says "**Decisions open (2):** **[alpha] Which school list?** Options: 1, 2.; **[beta] Bump node?** Rec: no."
says "**Parked (1):** 2026-11-23 alpha: needs his answer"
says "**Soak (now):** nothing (every soaked commit past live comes at or after a risky one)"
says "waits for your \`promote fffffff\`: Add a column (migration)"
says "**Auto-promoted:** 9999999 (live was 8888888)"
says "**Backups:** 1 of 2 pulls failed: teky-maddox: checksum mismatch; done 2026-11-23T16:31:43-05:00 status=1"
says "**alpha:** new 1, new nothing_fixable 1, recheck rechecked 1; lands started aaaaaaa; metric 0 -> 1; 1.55M tokens / 16 agents"
says "**beta:** ask 1, dependabot 1; 2k tokens / 1 agents"
grep -qF "ssh -o BatchMode=yes -o ConnectTimeout=10 me@backup.invalid tail -n 200 ~/Library/Logs/teky-backup-pull.log" "$STUB_LOG" ||
  fail "the backup log wasn't read from BACKUP_SSH"
grep -q "soak-check --lanes $tmp/notes/lanes" "$STUB_LOG" || fail "soak-check wasn't run on the ledgers"
! grep -q "soak-check.*--promote" "$STUB_LOG" || fail "the digest must never promote"
grep -q "land-status --json $tmp/land" "$STUB_LOG" || fail "land-status wasn't read from --land"
[[ ! -e $tmp/notes/lanes/digest-2026-11-23.md ]] || fail "wrote a file without --write"
[[ ! -e $FIX/mailed ]] || fail "mailed without --email"

echo "before Quinn onboards, risky commits are said to promote by themselves"
cat >"$FIX/soak" <<'EOF2'
{"verdict": "promote", "mode": "pre-onboarding", "sha": "fffffff6666", "reasons": [],
 "risky": [{"sha": "fffffff6666", "subject": "Add a column", "why": "migration"}]}
EOF2
run
says "promotes by itself: Add a column (migration)"
! grep -qF "waits for your" "$tmp/out" || fail "a pre-onboarding risky commit shouldn't wait for him"

echo "all pulls fine"
sed -i 's/status=1/status=0/' "$FIX/backups"
run
says "**Backups:** 2 pulls, all status=0"

echo "missing sources become couldn't-read lines, not a crash"
reset
rm -rf "$tmp/land"/* "$tmp/notes/refine"/* "$FIX/backups" "$tmp/notes/lanes"/*
echo "not json" >"$FIX/status"
: >"$FIX/soak"
run
[[ $status == 0 ]] || fail "exit status $status"
[[ $(head -1 "$tmp/out") == "# Lanes 2026-11-23: 0 landed, 0 failed, 0 parked, 0 tokens" ]] ||
  fail "headline is wrong: $(head -1 "$tmp/out")"
for what in "the lane ledgers" "$tmp/land/events" "land-status.sh --json" "decisions.md" "parked.md" \
  "soak-check.py's verdict: soak-check: ssh exited 255" \
  "the backup pull log: ssh: connect to host backup.invalid: timed out"; do
  grep -F "couldn't read" "$tmp/out" | grep -qF -- "$what" || fail "no couldn't-read line for $what"
done

echo "--write saves it once; --force overwrites"
reset
run --write
cmp -s "$tmp/out" "$tmp/notes/lanes/digest-2026-11-23.md" || fail "--write didn't save the digest"
echo old >"$tmp/notes/lanes/digest-2026-11-23.md"
run --write
[[ $(cat "$tmp/notes/lanes/digest-2026-11-23.md") == old ]] || fail "--write overwrote an existing digest"
grep -q "not overwritten" "$tmp/err" || fail "it should say it didn't overwrite"
run --write --force
cmp -s "$tmp/out" "$tmp/notes/lanes/digest-2026-11-23.md" || fail "--force didn't overwrite"

echo "a failed --write still emails"
reset
chmod a-w "$tmp/notes/lanes"
run --write --email
chmod u+w "$tmp/notes/lanes"
[[ $status == 0 ]] || fail "exit status $status"
grep -q "couldn't write" "$tmp/err" || fail "it should say the write failed"
[[ -s $FIX/mailed ]] || fail "it should still email"

echo "--email pipes it to teky send-note on the second Teky"
run --email
[[ $status == 0 ]] || fail "exit status $status"
grep -qF "ssh -o BatchMode=yes deploy@server.invalid cd ~/teky-second && docker compose -p teky-second --env-file deploy/.env -f compose.prod.yaml exec -T api teky send-note --subject 'Lanes 2026-11-23: 2 landed, 1 failed, 1 parked, 1.55M tokens'" "$STUB_LOG" ||
  fail "send-note wasn't run as expected: $(cat "$STUB_LOG")"
cmp -s "$tmp/out" "$FIX/mailed" || fail "the digest wasn't the email body"

echo "a failed send exits 1 and says so"
reset
echo 1 >"$FIX/ssh-exit"
run --email
[[ $status == 1 ]] || fail "exit status $status, expected 1"
grep -q "email not sent: send-note exited 1" "$tmp/err" || fail "it should say the email wasn't sent"

echo "--email skips a day already written unless --force"
rm -f "$FIX/ssh-exit" "$FIX/mailed"
echo old >"$tmp/notes/lanes/digest-2026-11-23.md"
run --email --write
[[ $status == 0 && ! -e $FIX/mailed ]] || fail "a day with a digest file was mailed again"
grep -q "went out already" "$tmp/err" || fail "it should say the day went out already"
run --email --write --force
[[ -s $FIX/mailed ]] || fail "--force should mail it again"

echo "the default day catches up on the newest missed day, at most 3 back"
reset
catch_up() {
  : >"$STUB_LOG"
  rm -f "$FIX/mailed"
  "$tmp/dev/scripts/lane-digest.py" --now 2026-11-26T13:10:00Z --lanes "$tmp/notes/lanes" --land "$tmp/land" "$@" \
    >"$tmp/out" 2>"$tmp/err" || fail "exit status $?"
}
day_is() { [[ $(head -1 "$tmp/out") == "# Lanes $1:"* ]] || fail "picked $(head -1 "$tmp/out"), expected $1"; }
catch_up
day_is 2026-11-25
touch "$tmp/notes/lanes/digest-2026-11-25.md"
catch_up --write --email
day_is 2026-11-24
[[ -s $tmp/notes/lanes/digest-2026-11-24.md && -s $FIX/mailed ]] || fail "the missed day wasn't written and mailed"
catch_up --write --email
day_is 2026-11-23
catch_up --write --email
[[ ! -e $FIX/mailed ]] || fail "with the last 3 days done, nothing should be mailed again"
grep -q "2026-11-25 went out already" "$tmp/err" || fail "it should fall back to yesterday and skip it"

echo "lane-digest: all passed"
