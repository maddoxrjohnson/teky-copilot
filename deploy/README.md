# Running a hosted Teky

One Teky on one server, for one person, reached at one hostname through Cloudflare Tunnel and
guarded by Cloudflare Access. Nothing on the server listens on a public port: cloudflared dials
out to Cloudflare and forwards requests to the API and dashboard containers.

Every command below runs from the checkout on the server and uses the same two flags, so it
helps to keep an alias:

```sh
alias dc='docker compose --env-file deploy/.env -f compose.prod.yaml'
```

The project is named `teky-prod`. Its volumes are `teky-prod_pgdata` (the database),
`teky-prod_teky-data` (profile, preferences, resume, Google client file, artifacts, saved
sign-ins) and `teky-prod_redis-data` (the job queue). `dc down` keeps them; `dc down -v`
deletes them, so never run that unless you mean to wipe the whole thing.

## 1. Prepare the server

On a fresh Ubuntu or Debian server:

```sh
curl -fsSL https://get.docker.com | sh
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

The tunnel is locally managed, so its routing rules live in this repo
(`cloudflared-config.example.yml`) rather than in the dashboard. On any machine with
`cloudflared` installed:

```sh
cloudflared tunnel login                       # opens a browser; pick the domain's zone
cloudflared tunnel create teky
cloudflared tunnel route dns teky teky.example.com
cloudflared tunnel token teky                  # prints the token
```

On the server:

```sh
cp deploy/cloudflared-config.example.yml deploy/cloudflared.yml
cp deploy/tunnel.env.example deploy/.env.tunnel && chmod 600 deploy/.env.tunnel   # paste the token
```

and replace `teky.example.com` with the real hostname in all three places. Requests for
`/api/...` and `/health` go to the API, everything else to the dashboard.

If `cloudflared tunnel info teky` or the dashboard shows the tunnel as dashboard-managed (for
example, it was made from the Zero Trust dashboard), the dashboard's public hostname rules are
used instead of this file. Then add the same rules there, in this order: path
`^/(api/.*|health)$` to `http://api:8000` with HTTP Host Header set to the hostname, then the
bare hostname to `http://web:3000`.

## 4. Cloudflare Access

In Zero Trust > Access > Applications, add self-hosted applications for the hostname. A more
specific path wins over a shorter one, which is what makes the split below work.

1. **Teky** (the whole hostname): an Allow policy for the people's emails (the user's and the
   operator's), session duration at least one week, "Bypass OPTIONS requests to origin" on. It
   must not accept the service token: the API has no login of its own, so a token this app
   accepts opens every dashboard route, and the token sits in every connection code and in the
   extension's storage.
2. **Teky copilot** (path `/api/copilot`): a Service Auth policy accepting one service token
   (Access > Service credentials > Service tokens; its id and secret go into
   `TEKY_ACCESS_CLIENT_ID` and `TEKY_ACCESS_CLIENT_SECRET`), plus the same email Allow policy.
   Bypass OPTIONS on here too, or the extension popup says "Can't reach Teky".
3. **Teky pairings** (path `/api/copilot/pairings`) and **Teky waiting** (path
   `/api/copilot/waiting`): human-only, the email Allow policy alone. Without these a leaked
   connection code could mint new pairings from curl, and revoking would do nothing.

`/health` can stay behind the main app; the containers check it from inside.

Nothing on the server checks that Access is in front of it, so a missing or mistyped Access app
leaves every page and API route open to anyone. After every change to Access, check from a
machine that isn't signed in that both are stopped by Access (a 302 to
`cloudflareaccess.com` or a 403; a 200 means the app is open):

```sh
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://teky.example.com/
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://teky.example.com/api/settings
```

After the first deploy, check that the service token gets a 403 from Access on the two
human-only paths:

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://teky.example.com/api/copilot/waiting \
  -H "CF-Access-Client-Id: $ID" -H "CF-Access-Client-Secret: $SECRET"
```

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
git fetch --depth 1 origin main
git checkout --detach FETCH_HEAD
dc build
dc up -d
```

`migrate` runs `alembic upgrade head` before the API and worker start again.

## 9. Roll back

`migrate` only upgrades, so going back across a migration needs its downgrade, and only the newer
code has it. Do it in this order, while the newer commit is still checked out:

```sh
# 1. back up first (section 11): a downgrade that drops a column loses its data
dc stop api worker
dc run --rm migrate alembic history | head  # find the revision the older commit expects
dc run --rm migrate alembic downgrade <that revision>  # skip if no migration was added since
git fetch --depth 1 origin <sha>    # the full 40-character SHA, copied from GitHub
git checkout --detach FETCH_HEAD
dc build
dc up -d
```

To come forward again, run the Update steps.

## 10. Logs

```sh
dc logs -f api worker        # follow
dc logs --since 1h worker    # the last hour
```

Logs are JSON lines, kept by Docker's `local` driver: 5 files of 20 MB per container, rotated.

## 11. Backups

See the backup section (Task 14).
