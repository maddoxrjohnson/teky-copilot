# Running a hosted Teky

One Teky on one server, for one person, reached at one hostname through Cloudflare Tunnel and
guarded by Cloudflare Access. A second Teky can share the server (section 12). Nothing on the server listens on a public port: cloudflared dials
out to Cloudflare and forwards requests to the API and dashboard containers.

Every command below runs from the checkout on the server and uses the same two flags, so it
helps to keep an alias:

```sh
alias dc='docker compose --env-file deploy/.env -f compose.prod.yaml'
```

The project is named `teky-prod` (a second stack sets its own name in its `deploy/.env`, and the
alias then works in its checkout too). Its volumes are `teky-prod_pgdata` (the database),
`teky-prod_teky-data` (profile, preferences, resume, Google client file, artifacts, saved
sign-ins) and `teky-prod_redis-data` (the job queue). A fourth, `teky-workday-pace`, is named
outright without the project prefix, so every stack on the server shares one Workday request pace
on the server's single IP (the second stack to start warns that the volume already exists). `dc
down` keeps them; `dc down -v` deletes them, so never run that unless you mean to wipe the whole
thing.

## 1. Prepare the server

On a fresh Ubuntu or Debian server:

```sh
curl -fsSL https://get.docker.com | sh
sudo apt-get install -y rsync     # for the off-server backup copy (section 11)
sudo usermod -aG docker "$USER"   # log out and back in afterwards
```

Leave the firewall closed to everything but SSH; the tunnel needs no inbound ports.

## 2. Clone the repo with a deploy key

```sh
ssh-keygen -t ed25519 -f ~/.ssh/teky_deploy -N ''
cat ~/.ssh/teky_deploy.pub
```

Add that public key to the GitHub repo under Settings > Deploy keys, read-only. Then:

```sh
cat >> ~/.ssh/config <<'EOF'
Host github-teky
  HostName github.com
  IdentityFile ~/.ssh/teky_deploy
EOF
git clone --depth 1 --single-branch git@github-teky:<owner>/teky.git ~/teky && cd ~/teky
```

Always shallow: the server gets the current commit's files and none of the history, which holds
personal details from before the repo was meant for anyone else. Updates and rollbacks below
fetch one commit at a time for the same reason.

## 3. Cloudflare Tunnel and DNS

Make the tunnel in the Zero Trust dashboard: Networks > Tunnels > Create a tunnel, named after
the person. The install screen shows commands ending in a long token starting `eyJ`; that token
is all you need from it (cloudflared runs in Docker, not from those commands). The screen waits
for a connector before letting you continue; leave it, open the tunnel from the list, and add two
public hostnames (newer layouts call them routes), in this order, since the first match wins:

1. The hostname with path `^/(api/.*|health)$`, service `http://api:8000`, and under
   Additional application settings > HTTP Settings, HTTP Host Header set to the hostname. The
   API refuses any other Host.
2. The bare hostname, service `http://web:3000`.

The tunnel shows as inactive until the stack is up. On the server:

```sh
cp deploy/tunnel.env.example deploy/.env.tunnel && chmod 600 deploy/.env.tunnel   # paste the token
cp deploy/cloudflared-config.example.yml deploy/cloudflared.yml
sed -i 's/teky\.example\.com/<the hostname>/g' deploy/cloudflared.yml
```

compose mounts `deploy/cloudflared.yml` whether or not it is used. With a dashboard tunnel the
dashboard's routes win, so the file only has to exist; keeping the same rules in it means a
locally managed tunnel (`cloudflared tunnel create`) would route the same way.

## 4. Cloudflare Access

In Zero Trust > Access > Applications, add two self-hosted applications for the hostname. Each
Access application is its own sign-in: the browser's session for one app doesn't count for
another, and the dashboard's background requests can't follow Access's redirect to sign in
again (they fail with "failed to fetch"). So every path the dashboard calls must sit in the
main app, and only the extension's own paths in the second.

1. **Teky** (the whole hostname, no path): an Allow policy for the people's emails (the user's
   and the operator's), session duration at least one week. It must not accept the service
   token: the token sits in every connection code and in the extension's storage.
2. **Teky copilot**: one destination per extension path, all on the hostname:
   `api/copilot/me`, `api/copilot/queue`, `api/copilot/match`, `api/copilot/jobs`,
   `api/copilot/applications` and `api/copilot/outreach`. Two policies: a Service Auth policy
   accepting one service token (Access > Service credentials > Service tokens, non-expiring;
   its id and secret go into `TEKY_ACCESS_CLIENT_ID` and `TEKY_ACCESS_CLIENT_SECRET`), and the
   same email Allow policy. Turn on "Bypass OPTIONS requests to origin" (under the app's CORS
   settings), or the extension popup says "Can't reach Teky".

`/api/copilot/pairings` and `/api/copilot/waiting` belong to the dashboard and stay in the main
app. The API refuses the service token there too (and anywhere outside the extension's paths),
so a leaked connection code can't mint new pairings. `/health` can stay behind the main app;
the containers check it from inside.

Then copy the team domain (`<team>.cloudflareaccess.com`, from Zero Trust > Settings) into
`TEKY_ACCESS_TEAM_DOMAIN` in deploy/.env, and both apps' "Application Audience (AUD) Tag" into
`TEKY_ACCESS_AUDIENCES`. The API won't start without them, and refuses with a 403 any request
(but `/health`) that reaches it without a valid Access token.

That check guards the API only: a missing or mistyped Access app still leaves the dashboard's
pages open. After every change to Access, check from a machine that isn't signed in that both
are stopped by Access (a 302 to `cloudflareaccess.com` or a 403; a 200 means the app is open):

```sh
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://teky.example.com/
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://teky.example.com/api/settings
```

After the first deploy, check the service token from the server (deploy/.env has it): the
extension's paths should answer 401 from Teky (Access let it through; Teky wants a pairing),
everything else 403 from Access.

```sh
ID=$(grep '^TEKY_ACCESS_CLIENT_ID=' deploy/.env | cut -d= -f2-)
SECRET=$(grep '^TEKY_ACCESS_CLIENT_SECRET=' deploy/.env | cut -d= -f2-)
for p in /api/copilot/me /api/copilot/pairings /api/copilot/waiting /api/settings /; do
  curl -s -o /dev/null -w "$p %{http_code}\n" https://teky.example.com$p \
    -H "CF-Access-Client-Id: $ID" -H "CF-Access-Client-Secret: $SECRET"
done
```

A practice harness (another Teky install that syncs ATS accounts and saved answers with this
one) needs a service token of its own; skip this without one. Make the token, then a third Access
app, **Teky harness**, on `<host>/api/harness` with a single Service Auth policy accepting only
that token. Add its AUD tag to `TEKY_ACCESS_AUDIENCES` and the token's client id to
`TEKY_ACCESS_HARNESS_CLIENT_ID`. The API refuses that token everywhere outside `/api/harness`,
and the extension's token there.

## 5. Google OAuth client

In Google Cloud Console, in a project with the Gmail API enabled:

1. OAuth consent screen: External, in Testing, with the person's Google account added as a test
   user. Tokens of an app in Testing expire after 7 days; Teky reminds them to reconnect.
2. Credentials > Create credentials > OAuth client ID > **Web application**, with the authorized
   redirect URI `https://teky.example.com/api/gmail/callback`.
3. Download the JSON and copy it into the data volume once the stack is up (step 7):

```sh
dc cp google_client.json api:/data/secrets/google_client.json
dc exec -u root api sh -c 'chown teky:teky /data/secrets/google_client.json && chmod 600 /data/secrets/google_client.json'
rm google_client.json
```

## 6. Fill in deploy/.env

```sh
cp deploy/env.example deploy/.env && chmod 600 deploy/.env
```

Fill in every value; each has a comment saying what it is for. The file is gitignored, and
`scripts/check-forbidden-files.sh` refuses it too. Dry run is fixed on in `compose.prod.yaml`:
approved applications stop right before Submit and wait for the person.

## 7. First deploy

```sh
dc build
dc up -d
dc ps -a         # migrate exited 0; the others running (cloudflared too), api and web healthy
```

Then copy in the Google client file (step 5), open `https://teky.example.com`, and the
onboarding wizard asks for the profile, preferences and resume.

## 8. Update

```sh
git fetch --depth 1 origin main  # the stack's UPDATE_BRANCH (live for a first stack that follows it)
git checkout --detach FETCH_HEAD
dc build
dc up -d
git rev-parse HEAD > ~/.local/state/teky-update/teky-prod/deployed  # once automatic updates are set up; the project's name
```

`migrate` runs `alembic upgrade head` before the API and worker start again.

### Automatic updates

`deploy/auto-update.sh` does the steps above whenever the branch it follows moves
(`UPDATE_BRANCH`, default `main`); `teky-update@<checkout>.timer` runs it every 5 minutes. Each run logs one line saying which commit it went from and to and how it
went. A run:

- does nothing when the branch is the commit it last brought up (kept in
  `~/.local/state/teky-update/<project>/deployed`; before the first update, whatever is checked
  out), so a run cut off partway, by a reboot say, is finished by the next one
- waits while Teky is in the middle of something a restart would cut off (see below), checking
  before the build and again just before the restart
- with something to do, takes the server's update lock, waiting up to `UPDATE_LOCK_WAIT` for
  another stack's update, so two stacks on one server never build, start or prune at once
- refuses when tracked files in the checkout are changed (the gitignored `deploy/.env` and
  friends are fine), and when Docker's disk has less than `UPDATE_MIN_FREE_GIB` (default 5) free
- only logs when GitHub can't be reached, and counts it as a failure once that has happened
  `UPDATE_FETCH_TRIES` (default 6, about half an hour) runs in a row
- builds the new commit; when that fails, checks the old one out again and rebuilds it. The
  running containers are never touched
- then takes the backups' lock, waiting up to `UPDATE_LOCK_WAIT` (default 30 minutes) for a
  running backup or restore, so it never changes anything during one
- runs `deploy/backup.sh` first when the new commit adds or changes a migration, and stops if
  that backup fails
- when the new commit doesn't come up healthy within `UPDATE_WAIT_TIMEOUT` (default 300
  seconds), rolls back to the old commit. The exception is a new commit whose migrations ran:
  then it leaves it in place and says so, and you roll back by hand as in section 9. A
  migration that fails to apply changes nothing (they all run in one transaction), so that
  rolls back too
- after an update or a rollback, removes unused images and trims Docker's build cache to
  `UPDATE_BUILD_CACHE_GIB` (default 5); each backend change otherwise leaves about 1 GB behind
- tries a failing commit 3 times (a run each), then gives up on it, so fix it with a newer
  commit on the branch. To retry it, delete its line from
  `~/.local/state/teky-update/<project>/failed`. Until the branch moves past it, every run fails
  again, keeping the ping check below down

An update waits while this Teky is preparing, submitting, tailoring a resume, reading an
uploaded resume or sending outreach, or while the extension is filling an application (one is
waiting for it and it has talked to Teky in the last 10 minutes). Each such run logs
`<from> -> <to>: waiting: <why>`, counts no attempt and tries again 5 minutes later:

```sh
journalctl -u teky-update@teky -n 20 | grep waiting:
```

Still waiting after `UPDATE_BUSY_ALERT_HOURS` (default 6), each run fails and pings `/fail` so
you hear about whatever is stuck, but it never restarts in the middle of it. Someone just
browsing the dashboard doesn't hold an update back: the restart is a blip of about 30 seconds,
and a save made during it fails with an error and can be made again. Something that starts
between the last check and the restart still gets to finish: the worker stops taking jobs and
waits up to about 7 minutes for running ones before it stops.

Settings live in `deploy/.env.update` (gitignored):

```sh
cp deploy/update.env.example deploy/.env.update && chmod 600 deploy/.env.update
```

Set `UPDATE_PING_URL` to a second healthchecks.io check with a 5-minute period and an hour's
grace. Every run pings it, including runs with nothing to do, and a failed one pings
`<url>/fail`, so you get an email when an update fails and when the timer stops running.

The script needs the backup directory from section 11 (it shares the backups' lock), so set
that up first. The units are templates: the instance is the checkout's directory under
`/home/deploy` (`teky` for `~/teky`). For a user other than `deploy`, edit `User` and the paths
in `deploy/teky-update@.service`. Then:

```sh
sudo cp deploy/teky-update@.service deploy/teky-update@.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now teky-update@teky.timer
systemctl list-timers 'teky-update@*'          # next run within 5 minutes
sudo systemctl start teky-update@teky.service  # one now, by hand
journalctl -u teky-update@teky -n 20           # ends with "is current" or "updated"
```

Moving an install from before these templates (units `teky-update` and `teky-backup`, state
straight in `~/.local/state/teky-update/`): stop and remove the old units, so two backup timers
don't fire together, and move the state into the project's directory:

```sh
sudo systemctl disable --now teky-update.timer teky-backup.timer
sudo rm /etc/systemd/system/teky-update.{service,timer} /etc/systemd/system/teky-backup.{service,timer}
mkdir -p ~/.local/state/teky-update/teky-prod
mv ~/.local/state/teky-update/{deployed,failed,attempts,fetch-failures} ~/.local/state/teky-update/teky-prod/ 2>/dev/null
```

then install the templates as above.

To pause updates, for example while rolling back by hand:
`sudo systemctl stop teky-update@teky.timer` (and `start` it again after). A reboot starts it
again; `disable` it to keep it off.

## 9. Roll back

`migrate` only upgrades, so going back across a migration needs its downgrade, and only the newer
code has it. Stop automatic updates first, or the next run puts the branch back within 5 minutes.
Then do it in this order, while the newer commit is still checked out:

```sh
sudo systemctl stop teky-update@teky.timer
rm -f ~/.local/state/teky-update/teky-prod/deployed  # it then goes by what's checked out
deploy/backup.sh  # back up first (section 11): a downgrade that drops a column loses its data
dc stop api worker
dc run --rm migrate alembic history | head  # find the revision the older commit expects
dc run --rm migrate alembic downgrade <that revision>  # skip if no migration was added since
git fetch --depth 1 origin <sha>    # the full 40-character SHA, copied from GitHub
git checkout --detach FETCH_HEAD
dc build
dc up -d
```

To come forward again, run the Update steps, or push the fix to the branch and
`sudo systemctl start teky-update@teky.timer`.

## 10. Logs

```sh
dc logs -f api worker        # follow
dc logs --since 1h worker    # the last hour
```

Logs are JSON lines, kept by Docker's `local` driver: 5 files of 20 MB per container, rotated.

## 11. Backups

`deploy/backup.sh` writes one dated directory (UTC, like `20261114-033012`) holding:

- `teky.dump`: the whole database (`pg_dump -Fc`)
- `teky-data.tar`: the whole `<project>_teky-data` volume, owners and modes kept
- `logs.txt.gz`: the last 25 hours of every container's logs
- `SHA256SUMS`

It does not hold the Redis job queue (a lost queue only means a few jobs run again) or
`deploy/.env`. Keep a copy of `deploy/.env` in a password manager: `TEKY_SECRET_KEY` in it
decrypts the stored Gmail tokens and ATS passwords, and a restore without it loses them.

The dump and the tar hold personal data, so the backup directory is 0700 and its files 0600.
After a good run, backups older than `BACKUP_KEEP_DAYS` (default 7) are removed from the server
and those older than `BACKUP_REMOTE_KEEP_DAYS` (default 30) from the remote. A failed run
removes nothing. A run refuses to start, again removing nothing, when the disk has less free
than twice the last backup plus 1 GiB (2 GiB before the first one).

### Settings

```sh
cp deploy/backup.env.example deploy/.env.backup && chmod 600 deploy/.env.backup
sudo install -d -o "$USER" -m 700 /var/backups/teky
```

Backup settings live in `deploy/.env.backup` (gitignored), never in `deploy/.env`, which is the
API's environment. Without `BACKUP_DIR`, `teky-prod` backs up to `/var/backups/teky` and any
other project to `/var/backups/<project>`. Without `BACKUP_REMOTE` the backups stay on the server only.

Set `BACKUP_PING_URL` to a check on healthchecks.io (or anything like it) with a one-day
period: each good run pings it and a failed one pings `<url>/fail`, so a backup that breaks
gets an email instead of going unnoticed.

### Off-server copy (Hetzner storage box)

Turn on SSH support for the box in the Hetzner console, then:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/teky-backup -N ''
ssh-keyscan -p 23 u123456.your-storagebox.de >> ~/.ssh/known_hosts
cat ~/.ssh/teky-backup.pub | ssh -p 23 u123456@u123456.your-storagebox.de install-ssh-key
ssh -p 23 -i ~/.ssh/teky-backup u123456@u123456.your-storagebox.de mkdir teky
```

and set `BACKUP_REMOTE=u123456@u123456.your-storagebox.de:teky`, `BACKUP_SSH_PORT=23` and
`BACKUP_SSH_KEY=/home/<you>/.ssh/teky-backup` in `deploy/.env.backup`. Keep the storage
box's password in the password manager next to `deploy/.env`. Each run uploads every local
backup the remote doesn't fully have yet, so a failed upload is finished the next night; a
remote directory without `SHA256SUMS` is one that didn't finish.

### Nightly timer

A template like the update units (instance = checkout directory; for a user other than
`deploy`, edit `User` and the paths in `deploy/teky-backup@.service`):

```sh
sudo cp deploy/teky-backup@.service deploy/teky-backup@.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now teky-backup@teky.timer
systemctl list-timers 'teky-backup@*'          # next run around 03:30
sudo systemctl start teky-backup@teky.service  # one now, by hand
journalctl -u teky-backup@teky -n 20           # ends with "wrote /var/backups/teky/<date>"
```

`deploy/backup.sh` also runs fine by hand from the checkout.

### Restore

```sh
deploy/restore.sh /var/backups/teky/<date>         # checks SHA256SUMS, says what it will replace
deploy/restore.sh /var/backups/teky/<date> --yes
```

It stops api, worker and web, then backs up the current state as a normal dated backup and
prints its name, so a wrong restore can be undone by restoring that one. Only then does it
replace the database and everything in the data volume, run `migrate`, and start again whatever
was running. If `migrate` fails it starts nothing and says so. If the current database can't
be dumped, the restore refuses; `--no-backup` skips that backup when you're sure. It also works
with the stack down (it starts postgres alone and leaves the rest down; `dc up -d` afterwards).

On a new server:

1. Do sections 1 to 7, putting `deploy/.env` back from the password manager instead of making a
   new one, so `TEKY_SECRET_KEY` still matches. `dc up -d` creates the volumes.
2. Redo the Settings and storage box steps above: `deploy/.env.backup`, the `install -d` of
   `/var/backups/teky`, the ssh key (install it with the storage box password), and
   `known_hosts`.
3. Copy the backup down, keeping its 0600 modes, then restore it:

```sh
rsync -rtp -e 'ssh -p 23 -i ~/.ssh/teky-backup' u123456@u123456.your-storagebox.de:teky/<date> /var/backups/teky/
deploy/restore.sh /var/backups/teky/<date> --yes
```

## 12. A second Teky on the same server

A second stack, for trying each commit before the first one gets it, runs from its own checkout
(under the same user, which the updaters' shared lock relies on) with its own project, volumes, tunnel, Access apps and secrets. Both use the same compose file,
so they stay identical apart from `deploy/.env`. The second follows `main`; the first follows
`live`, which moves only when you promote a commit the second is already running.

On the server, as the deploy user (`teky-second` stands for its name throughout):

```sh
git clone --depth 1 --single-branch git@github-teky:<owner>/teky.git ~/teky-second && cd ~/teky-second
cp deploy/env.example deploy/.env && chmod 600 deploy/.env
```

Fill in `deploy/.env` as in section 6, with `COMPOSE_PROJECT_NAME=teky-second`, its own
hostname, new passwords and secret key, and the AUD tags and service token of its own Access
apps (sections 3 and 4 again, for the new hostname and a new tunnel; its Google client needs the
new redirect URI added, section 5). Then `deploy/.env.tunnel`, `deploy/cloudflared.yml`,
`deploy/.env.update` and `deploy/.env.backup` as before; the backups go to
`/var/backups/teky-second` unless `BACKUP_DIR` says otherwise, and a storage box copy needs its
own `BACKUP_REMOTE` directory. Give it its own `UPDATE_PING_URL` and `BACKUP_PING_URL` checks:
with one shared check, one stack's good ping hides the other's failure. Deploy it as in
section 7, then:

```sh
sudo install -d -o "$USER" -m 700 /var/backups/teky-second
sudo systemctl enable --now teky-update@teky-second.timer teky-backup@teky-second.timer
# An hour after the first stack's backup:
sudo systemctl edit teky-backup@teky-second.timer   # [Timer] OnCalendar= then OnCalendar=*-*-* 04:30:00
docker compose ls                                   # teky-prod and teky-second, both running
```

The two updaters share one lock, so when both have something to do, one waits for the other.
The scripts refuse to touch a project whose containers were started from another checkout, so
a `deploy/.env` missing its `COMPOSE_PROJECT_NAME` fails instead of taking over the first stack.

### Following live

The updater doesn't check that a branch only moves forward, and going back across a migration
needs section 9, so switch the first stack over in this order, with `main` not moving meanwhile:

```sh
sudo systemctl stop teky-update@teky.timer
cat ~/.local/state/teky-update/teky-prod/deployed  # what it runs; if missing, git -C ~/teky rev-parse HEAD
git push origin <that sha>:refs/heads/live         # from your own clone
echo UPDATE_BRANCH=live >> ~/teky/deploy/.env.update
sudo systemctl start teky-update@teky.timer
journalctl -u teky-update@teky -n 5                # "<sha> is current"
```

After that, only `scripts/promote-live.sh <sha>` moves it, from your own clone with
`deploy/.env.promote` filled in from `deploy/promote.env.example`. It refuses unless the commit
is on `main`, is what the second stack runs now (it reads its `deployed` file over ssh) and comes
after `live`, then pushes it to `live`; the first stack updates within 5 minutes. With `--soaked`
the commit may be behind what the second stack runs now, as long as it once ran exactly that
commit.

`scripts/soak-check.py` decides when a commit is ready and can run the promotion itself
(`--promote`, which calls `promote-live.sh --soaked`). A commit has soaked when the second stack
has run it, and what it runs now still contains it, for 48 hours (`--hours`). The check also wants
no new error events in the API's and worker's logs since that deploy started (compared with the 48
hours before it), every container of the second stack up and healthy, and the first stack not busy
filling or sending anything. Some commits never promote on their own, because they touch what
is risky to get wrong: migrations, submit and dry-run code, the blocked-host list, answer honesty,
auth and Access, ATS account sync, and the backup, restore and fresh-start scripts. They wait for
a manual `promote-live.sh <sha>`, and the check lists which commits held it back and why.

Until the first stack's user has onboarded (it has no `/data/profile.yaml`,
`/data/preferences.yaml` or file in `/data/resume/`), the check runs in a pre-onboarding mode with
no soak: it promotes the commit the second stack runs now, risky ones included, once that stack has
been up 10 minutes with healthy containers that haven't restarted and the first stack isn't busy.
It reads its settings from `deploy/.env.promote`.

## 13. Start over with an empty Teky

`deploy/fresh-start.sh` wipes one stack back to a fresh install: an empty database (migrated to
head), an empty job queue, and `/data` without `profile.yaml`, `preferences*.yaml`, `resume/` and
`artifacts/`. It keeps `secrets/` (the Google client file) and `sign-ins/`. Pairings and the Gmail
link live in the database, so they go too: sign in, run onboarding and pair the extension again.

```sh
deploy/fresh-start.sh --project teky-second --confirm teky-second.example.com --dry-run
deploy/fresh-start.sh --project teky-second --confirm teky-second.example.com
```

Run it as the user that owns the checkout (the one the updater and backup timers run as).
`--project` must be the project this checkout's `deploy/.env` names, and `--confirm` the host in
its `TEKY_PUBLIC_URL`, so a typo can't wipe the other stack. It refuses while `teky busy` says an
application or a send is running (or can't say), while the updater or a backup runs, and when
the volume doesn't exist. The dry run makes the same checks except the two locks, and lists what
would go and what stays. A real run stops api, worker and web, takes a dated backup the way
`restore.sh` does (it prints its name; to undo the wipe, restore that one with section 11's
`restore.sh`). That backup isn't copied off the server until the next nightly run, and is pruned
after `BACKUP_KEEP_DAYS` like the others. Then it drops the database, flushes redis, removes those
files and runs `dc up -d`. If the backup fails it wipes nothing and starts again what was running;
if a later step fails it stops there with api, worker and web stopped and says so.

Anything to keep (sent applications, ATS accounts, your answers, the watchlist) must be exported
first with `teky carry-over export`; after the wipe it exists only in that backup.
