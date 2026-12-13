export const meta = {
  name: 'lane-cycle',
  description: 'One Teky lane-loop cycle for one lane (from scripts/lane-next.py): fix test-first in the lane worktree, review by tier, commit, start the land; or a reland or a harness recheck',
  whenToUse: 'The lanes skill, one run per tick; args = lane-next.py output {lane, action, why, inputs} plus {date, focus?, exclude?}',
  phases: [
    { title: 'Prepare', detail: 'lane worktree clean and on origin/main (or on its failed land)' },
    { title: 'Pick', detail: 'lane A: harness backlog, stale/near-review ranking; stale picks rechecked on the harness' },
    { title: 'Diagnose', detail: 'real trace DOM first (deep, Opus medium); at most 5 per cycle' },
    { title: 'Fix', detail: 'test-first, targeted tests; Sonnet high, Opus medium, deep' },
    { title: 'Review', detail: 'review-tier.py decides; reviewer, fixes, fix-diff re-review at medium' },
    { title: 'Land', detail: 'commit as Maddox; returns land_cmd for the main session to run' },
    { title: 'Recheck', detail: 'practice.sh --remote recheck of the landed apps, metric into the ledger' },
  ],
}

// ---------- inputs and limits ----------
const A = args || {}
const LANE = String(A.lane || '')
const ACTION = String(A.action || '')
const IN = A.inputs || {}
const DATE = String(A.date || 'unknown-date')
const ROOT = '<repo>'
const WT = `${ROOT}/.claude/worktrees/${LANE}`
const BRANCH = `lane/${LANE}`
const TAG = `${DATE}-${LANE}-${ACTION}`
const LEDGER = `${ROOT}/scripts/lane-ledger.py`
const LAND_LOG = `${ROOT}/var/logs/land-${TAG}.log`
const PATCHES = `${ROOT}/var/lanes/patches`
// Hard limits (plan step 7): two items reach the fix ladder, five diagnoses, one review round plus
// a re-review of its fix diff. A token cap comes after a week of ledger data.
const MAX_FIX_ITEMS = 2
const MAX_DIAGNOSES = 5
const MAX_STALE_RECHECKS = 3
const CYCLES = ['new', 'fix-failure', 'fix-main', 'reland', 'flake', 'recheck', 'dependabot']

const tokens0 = budget.spent()
let agentCount = 0
// The worktree's head after Prepare: the cycle's change is everything after it.
let PREPARED = ''
// A restore that left the worktree dirty: no further item may pick its leftovers up.
let dirty = false
// A self-picked S/C cycle: every ledger line it writes carries pick: true (lane-next's backoff).
let PICKED = false
// Quinn's practice persona (lane A): his own harness checkout and backlog, and persona on every
// ledger line. A Quinn pick with nothing fixable clears it and runs the usual pick instead.
let PERSONA = IN.persona === 'quinn' ? 'quinn' : null
const VM_DIR = () => (PERSONA ? 'teky-practice-quinn' : 'teky-practice')
const PDIR = () => (PERSONA ? 'var/practice-quinn' : 'var/practice')
const PRACTICE = () => `scripts/practice.sh --remote${PERSONA ? ' --persona quinn' : ''}`
const withPersona = (e) => (PERSONA ? { ...e, persona: PERSONA } : e)
const out = {
  lane: LANE,
  action: ACTION,
  outcome: 'nothing',
  item: null,
  sha: null,
  tier: null,
  land_log: null,
  land_pid: null,
  land_cmd: null,
  after_land: [],
  refused_line: null,
  recheck_ids: [],
  metric: null,
  needs_decision: [],
  parked: [],
  problems: [],
  tell: [],
  needed_reports: [],
  report_cmds: null,
  tokens: 0,
  agents: 0,
}

// Bash results don't always carry an exit status, so each command prints its own.
const withExit = (cmd) => `( ${cmd} ); echo "[exit $?]"`
const EXIT_NOTE = 'Its exit status is the number in the "[exit N]" line the command prints last; never report -1 for a command you ran.'

// Read the "[exit N]" lines withExit prints (the command's, then the tick's) over what the agent
// reported, and keep them out of stdout.
function fixExit(r) {
  if (!r) return r
  const text = String(r.stdout ?? '')
  const marks = [...text.matchAll(/^\[exit (-?\d+)\]\s*$/gm)].map((m) => Number(m[1]))
  if (marks.length) {
    r.exit = marks[0]
    if (marks.length > 1 && 'tick_exit' in r) r.tick_exit = marks[1]
  }
  r.stdout = text.replace(/^\[exit -?\d+\]\s*$/gm, '').trim()
  return r
}

// Practice runs outlive the agent that starts them (workflow agents can be made to return
// before a long run ends): setsid+nohup, pid in <log>.pid, exit code in <log>.exit. The log name
// carries a hash of the command so a stale log from another run is never mistaken for this one.
const cmdHash = (c) => { let h = 0; for (const ch of c) h = (h * 31 + ch.charCodeAt(0)) >>> 0; return h.toString(36) }
const detached = (cmd, base, mins) => {
  const log = base.replace(/\.log$/, `-${cmdHash(cmd)}.log`)
  return `Log: ${log}. First check its state: if ${log}.exit exists, the run already finished (its content is the exit code): don't start it, go to the next step. Else if ${log}.pid exists and \`kill -0 $(cat ${log}.pid)\` succeeds, it is still running: don't start it, wait (below). Otherwise start it detached so it survives your turn ending: \`cd ${ROOT} && rm -f ${log}.exit ${log}.pid && setsid nohup bash -c ${shq(`echo $$ > ${log}.pid; ${cmd} > ${log} 2>&1; echo $? > ${log}.exit`)} > /dev/null 2>&1 < /dev/null &\` (a normal foreground Bash call; it returns at once). It takes ${mins} minutes. To wait, start exactly ONE Monitor with an until-loop on \`test -f ${log}.exit\`, checking every few minutes, and wait for its notification; never a second watcher, background sleep loop or poll. If you are made to return before ${log}.exit exists, return ran=false with problems "still running: ${log}" (the run goes on; the next cycle picks its result up).`
}

const SAFETY = `Account safety (non-negotiable):
- Never fetch or automate LinkedIn, Indeed, Handshake or Hiring Cafe (teky.http.is_blocked_host). Never solve a CAPTCHA; never pass a login wall Teky isn't built for. Keep the human pacing.
- Practice runs only on the harness: \`${ROOT}/scripts/practice.sh --remote run ...\` (or \`--remote --persona quinn run|seed\` for Quinn's persona; dry run forced; it enforces the per-company and per-host limits; never work around them). Never run practice.sh without --remote, and never start, stop or restart Teky's local services.
- Never approve or submit; never call approve, reviews or submit_for_real.
- No real profile data in any committed file (fixtures, NOTES.md, test names): use the test persona's values (backend/tests/fixtures/profile.yaml) or describe them. Before handing back, grep your new files for each personal value you saw in the real trace.
- Never ssh to maddox.teky.example.com (deploy@server.example.com): agents are denied there; the main session runs its commands and passes their output in.
- Never git stash, git reset --hard or git clean -fdx. Never plain \`git push\`; never run scripts/land.sh yourself (the Land step starts it). Agent files (.notes/, .claude/, CLAUDE.md) never go into git.`

const CRITICAL = `Critical list: if the change would need any of these, stop and return needs_decision instead:
- fetching or automating any site or API in a new way, or anything near a service's terms
- pacing, account creation, sign-in, CAPTCHA or submit behaviour
- an answer that states a fact about Maddox the profile doesn't support (honesty)
- teky_real migrations, deleting or bulk-changing real data
- new LLM calls per job, a new paid service, or more cost
- product behaviour beyond filling: scoring, anything that reaches Quinn, the live branch
- weakening a rule in CLAUDE.md, or a test`

const TESTS = `Tests (his rule 11-20): run only the tests you write or change and their close neighbours, by node id or -k, a minute or two: see each new test fail first, then pass. Never run a whole adapter file (test_workday.py is ~20 min), all of backend/tests/apply or the whole suite: the land's CI on the Mac runs all of it. Backend lint: \`cd ${WT}/backend && uv run ruff format . && uv run ruff check . && uv run mypy\`. Web/extension: their pnpm format:check, lint, typecheck and only the touched test files. One local test run at a time (pytest waits on ~/.cache/teky/test.lock); this worktree has its own test DB (backend/tests/lanes.py).`

const WHERE = `Work only in the lane worktree ${WT} (branch ${BRANCH}); never edit ${ROOT} itself, except logs under ${ROOT}/var/.`

// ---------- schemas ----------
const DECISION = {
  type: 'object',
  properties: {
    question: { type: 'string' },
    options: { type: 'array', items: { type: 'string' } },
    recommendation: { type: 'string' },
  },
  required: ['question', 'options', 'recommendation'],
}
const PREP = {
  type: 'object',
  properties: {
    ready: { type: 'boolean' },
    head: { type: 'string', description: 'short sha of the worktree HEAD after preparing' },
    held_branch: { type: 'string', description: 'branch the unlanded commits were moved to (fix-main only); empty if none' },
    problems: { type: 'string', description: 'why it is not ready; empty if ready' },
  },
  required: ['ready', 'head', 'problems'],
}
const CLUSTER = {
  type: 'object',
  properties: {
    key: { type: 'string' },
    kind: { type: 'string', enum: ['mechanical', 'link_miss', 'answerable', 'personal', 'policy'] },
    adapter: { type: 'string' },
    reason: { type: 'string' },
    label: { type: 'string' },
    count: { type: 'integer' },
    application_ids: { type: 'array', items: { type: 'string' } },
    traces: { type: 'array', items: { type: 'string' } },
    near_review: { type: 'integer' },
    stale: { type: 'boolean' },
    decided: { type: 'boolean', description: 'a guidance.json entry covers it' },
  },
  required: ['key', 'kind', 'adapter', 'reason', 'label', 'count', 'application_ids', 'stale'],
}
const PICK = {
  type: 'object',
  properties: {
    ran_practice: { type: 'boolean' },
    headline: { type: 'string', description: 'scoreboard headline, verbatim' },
    clusters: { type: 'array', items: CLUSTER, maxItems: 20 },
    closed_ids: { type: 'array', items: { type: 'string' }, description: 'every application id in a backlog cluster whose reason says the posting is no longer accepting applications' },
    filter_kept: { type: 'integer', description: 'the "kept" number pick_filter.py printed' },
    filter_dropped: { type: 'array', items: { type: 'string' }, description: 'every key pick_filter.py printed under "dropped" (all reasons), each copied exactly' },
    problems: { type: 'string' },
  },
  required: ['ran_practice', 'headline', 'clusters', 'filter_kept', 'filter_dropped', 'problems'],
}
const RECHECK = {
  type: 'object',
  properties: {
    ran: { type: 'boolean' },
    log: { type: 'string' },
    apps: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          app_id: { type: 'string' },
          status: { type: 'string', description: 'its status after the run (withdrawn if the run skipped it as withdrawn), or not_run if the run never reached it (limit, error)' },
          stops: { type: 'array', items: { type: 'string', description: 'cluster key' } },
          closed: { type: 'boolean', description: 'the run found its posting closed (no longer accepting applications)' },
        },
        required: ['app_id', 'status', 'stops'],
      },
    },
    headline: { type: 'string' },
    problems: { type: 'string' },
  },
  required: ['ran', 'apps', 'problems'],
}
const DIAG = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['brief', 'needs_decision', 'already_fixed', 'not_reproducible', 'honest_stop'] },
    root_cause: { type: 'string', description: 'path:line plus one or two sentences' },
    real_dom_evidence: { type: 'string', description: 'quoted facts from the real trace the fix depends on; required for a lane A brief' },
    brief: { type: 'string', description: 'for the implementer: behaviour, files, the failing test to write first, test command' },
    files: { type: 'array', items: { type: 'string' } },
    test_command: { type: 'string' },
    fixture_paths: { type: 'array', items: { type: 'string' } },
    wrote_files: { type: 'boolean', description: 'true if you created or changed any file in the worktree' },
    diagnosed_app_id: { type: 'string', description: 'lane A: the application whose real trace the diagnosis used; empty if none' },
    decision: DECISION,
  },
  required: ['status', 'root_cause', 'wrote_files'],
}
const FIX = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['done', 'failed'] },
    summary: { type: 'string' },
    commit_subject: { type: 'string', description: 'one plain-English subject in the repo\'s style' },
    files_changed: { type: 'array', items: { type: 'string' } },
    tests: { type: 'string', description: 'commands and pass/fail counts; say which new test failed first' },
  },
  required: ['status', 'summary', 'commit_subject', 'files_changed', 'tests'],
}
const TIER = {
  type: 'object',
  properties: {
    tier: { type: 'string', enum: ['none', 'review'] },
    reasons: { type: 'array', items: { type: 'string' } },
    diff_path: { type: 'string' },
  },
  required: ['tier', 'reasons', 'diff_path'],
}
const REVIEW = {
  type: 'object',
  properties: {
    blocking: { type: 'array', items: { type: 'string', description: 'path:line - problem - fix' } },
    nonblocking: { type: 'array', items: { type: 'string' } },
    tos_flags: { type: 'array', items: { type: 'string' } },
  },
  required: ['blocking', 'nonblocking', 'tos_flags'],
}
const COMMIT = {
  type: 'object',
  properties: { sha: { type: 'string' }, ok: { type: 'boolean' }, detail: { type: 'string' }, now_utc: { type: 'string', description: 'output of date -u +%Y-%m-%dT%H:%M:%SZ' } },
  required: ['sha', 'ok', 'detail'],
}
const RAN = {
  type: 'object',
  properties: {
    exit: { type: 'integer', description: 'exit status of the ledger command' },
    stdout: { type: 'string', description: 'its stdout, verbatim' },
    stderr: { type: 'string', description: 'its stderr, verbatim (last lines)' },
    tick_exit: { type: 'integer', description: 'exit status of the tick command; -1 if none was given' },
  },
  required: ['exit', 'stdout', 'stderr', 'tick_exit'],
}
const DEPS_PREP = {
  type: 'object',
  properties: {
    exit: { type: 'integer', description: 'exit status of land-dependabot.sh' },
    stdout: { type: 'string', description: 'its stdout, verbatim' },
    stderr: { type: 'string', description: 'its stderr, verbatim (last lines)' },
    ahead: { type: 'integer', description: 'the rev-list count; -1 if it was not run' },
    head: { type: 'string', description: 'the short sha of the worktree HEAD; empty if not run' },
  },
  required: ['exit', 'stdout', 'stderr', 'ahead', 'head'],
}
const APP_FACTS = {
  type: 'object',
  properties: {
    ran: { type: 'boolean' },
    apps: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          app_id: { type: 'string' },
          status: { type: 'string' },
          failure: { type: 'string' },
          closed: { type: 'boolean' },
          adapter: { type: 'string' },
          ats: { type: 'string' },
        },
        required: ['app_id', 'status', 'closed', 'adapter', 'ats'],
      },
    },
    problems: { type: 'string' },
  },
  required: ['ran', 'apps', 'problems'],
}
const C_PICK = {
  type: 'object',
  properties: {
    ran: { type: 'boolean' },
    used_examples: { type: 'boolean', description: 'false if --examples was refused and plain ratings-eval ran' },
    rated: { type: 'integer', description: 'sum of the n column over the bands' },
    metric: { type: 'string', description: 'the metric line, verbatim' },
    table: { type: 'string', description: 'the band table and "by source" line, verbatim' },
    candidates: {
      type: 'array',
      maxItems: 12,
      items: {
        type: 'object',
        properties: {
          kind: { type: 'string', enum: ['band', 'reason'] },
          name: { type: 'string', description: 'band name (high/middle/low) or a short reason theme, e.g. "senior titles" or "location"' },
          disagreements: { type: 'integer', description: 'rated yes but scored low, plus rated no but scored high, in this band or with this reason' },
          examples: { type: 'array', maxItems: 10, items: { type: 'string', description: 'one example job, verbatim from the output (id, fit, title | company | location, reason, scored)' } },
        },
        required: ['kind', 'name', 'disagreements', 'examples'],
      },
    },
    now_utc: { type: 'string' },
    problems: { type: 'string' },
  },
  required: ['ran', 'used_examples', 'rated', 'metric', 'table', 'candidates', 'problems'],
}
const S_PICK = {
  type: 'object',
  properties: {
    ran: { type: 'boolean' },
    report: { type: 'string', description: 'the rows of the three outputs that matter, verbatim (at most ~40 lines)' },
    candidates: {
      type: 'array',
      maxItems: 12,
      items: {
        type: 'object',
        properties: {
          source: { type: 'string', description: 'as in the source column, e.g. adzuna' },
          pool: { type: 'string', enum: ['user', 'quinn'] },
          cause: { type: 'string', enum: ['linking', 'polling', 'queries'] },
          lost: { type: 'integer', description: 'jobs lost per 7 days on the way to a good fit on a fillable ATS' },
          before: { type: 'number', description: 'fillable_ats per 7 days for this source and pool, summed over its via rows, from the sources-metric of the pool\'s host' },
          rows: { type: 'string', description: 'its report rows, verbatim' },
          why: { type: 'string' },
        },
        required: ['source', 'pool', 'cause', 'lost', 'before', 'rows', 'why'],
      },
    },
    now_utc: { type: 'string' },
    problems: { type: 'string' },
  },
  required: ['ran', 'report', 'candidates', 'problems'],
}
const RATINGS_RECHECK = {
  type: 'object',
  properties: {
    landed_sha: { type: 'string', description: 'the sha on origin/main that carries the change; empty if none found' },
    deployed: { type: 'boolean' },
    ran: { type: 'boolean' },
    metric: { type: 'string', description: 'the metric line, verbatim' },
    table: { type: 'string' },
    problems: { type: 'string' },
  },
  required: ['landed_sha', 'deployed', 'ran', 'metric', 'problems'],
}
const SOURCES_RECHECK = {
  type: 'object',
  properties: {
    ran: { type: 'boolean' },
    now_utc: { type: 'string' },
    window_days: { type: 'number', description: 'from the "window" note line: its length in days' },
    jobs: { type: 'integer' },
    company_page: { type: 'integer' },
    fillable_ats: { type: 'integer' },
    rows: { type: 'string' },
    problems: { type: 'string' },
  },
  required: ['ran', 'now_utc', 'window_days', 'jobs', 'company_page', 'fillable_ats', 'rows', 'problems'],
}
const RESTORE = {
  type: 'object',
  properties: { clean: { type: 'boolean' }, patch: { type: 'string' }, detail: { type: 'string' } },
  required: ['clean', 'detail'],
}

// ---------- helpers ----------
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const lc = (s) => String(s || '').toLowerCase()
const sansAdapter = (k) => lc(k).split('|').slice(1).map((p) => p.trim()).join(' | ')
// Whether an app still stops on a target. A fix that only rewords its stop must not count as
// gone (b5310f3, aed8edb both read "gone" while the apps still stopped): the same field label,
// or for a page-level stop (no label) any other page-level stop, is the same stop. A direct item
// has no cluster key, so only an app with no stops at all shows it gone.
function stillStopped(stops, item) {
  if (!stops.length) return false
  if (!lc(item).includes('|')) {
    // A [direct] item names its field in quotes ('Workday "School or University" ...'): a stop
    // on a later field means this one is gone. Without a quoted name, any stop counts.
    const named = [...String(item).matchAll(/"([^"]{4,80})"/g)].map((m) => lc(m[1]))
    if (!named.length) return true
    return stops.some((s) => named.some((n) => lc(s).includes(n)))
  }
  const parts = (k) => lc(k).split('|').map((p) => p.trim())
  const label = parts(item)[2] || ''
  // A label inside another stop's text (Workday's 'kept My Experience: ... School or University is
  // required') is the same field still failing.
  return stops.some((s) => sansAdapter(s) === sansAdapter(item) || (parts(s)[2] || '') === label || (label.length > 3 && lc(s).includes(label)))
}
const shq = (s) => `'${String(s).replace(/'/g, `'\\''`)}'`
// An argument the command-running agent can't mangle: it retypes commands, and a JSON value full
// of \" escapes came back broken (11-24, Workday item quoting "old-mail fix").
const B64 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
function b64(text) {
  const bytes = unescape(encodeURIComponent(String(text)))
  let out = ''
  for (let i = 0; i < bytes.length; i += 3) {
    const [a, b, c] = [bytes.charCodeAt(i), bytes.charCodeAt(i + 1), bytes.charCodeAt(i + 2)]
    const n = (a << 16) | ((b || 0) << 8) | (c || 0)
    out += B64[(n >> 18) & 63] + B64[(n >> 12) & 63]
    out += i + 1 < bytes.length ? B64[(n >> 6) & 63] : '='
    out += i + 2 < bytes.length ? B64[n & 63] : '='
  }
  return out
}
const barg = (s) => `"$(printf %s ${b64(s)} | base64 -d)"`
const short = (s, n) => String(s || '').replace(/\s+/g, ' ').slice(0, n)

// Read-only teky commands on maddox.teky.example.com and on the practice harness's VM.
const MADDOX_SSH = 'ssh deploy@server.example.com'
const onMaddox = (cmd) => `${MADDOX_SSH} ${shq(`cd ~/teky-maddox && docker compose -p teky-maddox --env-file deploy/.env -f compose.prod.yaml exec -T api teky ${cmd}`)}`
const IN_VM = () => `ssh teky-harness "ssh -F \\$HOME/.colima/_lima/colima/ssh.config lima-colima 'cd ${VM_DIR()}/backend && ~/.local/bin/uv run --frozen`
const onHarness = (cmd) => `${IN_VM()} teky ${cmd}'"`
// quinn-pool jobs come from the harness's practice ingest; the user pool's real numbers are on maddox.
const poolHost = (pool) => (lc(pool) === 'quinn' ? 'harness' : 'maddox')
const DAY_MS = 24 * 3600 * 1000
const isoPlus = (iso, days) => {
  const t = Date.parse(String(iso || ''))
  return Number.isFinite(t) ? new Date(t + days * DAY_MS).toISOString().replace(/\.\d{3}Z$/, 'Z') : null
}
const num = (s) => {
  const m = String(s ?? '').match(/-?\d+(\.\d+)?/)
  return m ? Number(m[0]) : null
}

// ---------- maddox reports: agents can't ssh there (the permission checker denies it) ----------
// The main session runs the read-only maddox commands and passes their stdout in args.reports;
// onMaddox only builds those commands for it (report_cmds).
const SHA = /^[0-9a-f]{7,40}$/
const sinceOf = (t) => (t.not_before ? isoPlus(t.not_before, -(t.window_days || 7)) : null)
const sinceKey = (since) => (since ? `sources_metric_since.${since}` : 'sources_metric_user')
// deployed may be keyed by the target's sha or the sha main carries it under.
function shaGet(map, ...shas) {
  for (const s of shas) {
    if (!s) continue
    for (const [k, v] of Object.entries(map || {})) if (k.length >= 7 && (k.startsWith(s) || s.startsWith(k))) return v
  }
  return undefined
}
// true or false only for a clear answer; anything else (null, "unknown", junk) is asked for again.
function deployedVal(v) {
  if (v === true || v === false) return v
  const t = typeof v === 'string' ? v.trim().toLowerCase() : ''
  return t === 'true' ? true : t === 'false' ? false : undefined
}
// Outputs lose leading blank lines and trailing whitespace (columns stay aligned); single values are trimmed.
function cleanReports(raw) {
  const r = raw && typeof raw === 'object' ? raw : {}
  const text = (v) => (typeof v === 'string' && v.trim() ? v.replace(/^(\s*\n)+/, '').trimEnd() : v === null ? null : undefined)
  const one = (v) => (typeof v === 'string' && v.trim() ? v.trim() : undefined)
  const out = {}
  for (const k of ['ratings_eval_examples', 'ratings_eval', 'sources_report', 'sources_metric_user']) out[k] = text(r[k])
  out.sources_metric_since = Object.fromEntries(Object.entries(r.sources_metric_since || {}).map(([k, v]) => [k.trim(), text(v)]))
  out.deployed = Object.fromEntries(Object.entries(r.deployed || {}).map(([k, v]) => [k.trim(), deployedVal(v)]))
  out.ran_at_utc = one(r.ran_at_utc)
  out.maddox_head = one(r.maddox_head)
  return out
}
function sinceReport(r, since) {
  const v = since ? (r.sources_metric_since || {})[since] : r.sources_metric_user
  return typeof v === 'string' ? v : null
}
function neededReports(a) {
  const r = cleanReports(a && a.reports)
  const inp = (a && a.inputs) || {}
  const has = (v) => typeof v === 'string'
  const need = []
  let maddox = false
  if (a && a.action === 'new' && inp.pick && !inp.item) {
    maddox = a.lane === 'scoring' || a.lane === 'sources'
    if (a.lane === 'scoring' && !has(r.ratings_eval_examples) && !has(r.ratings_eval)) need.push(r.ratings_eval_examples === null ? 'ratings_eval' : 'ratings_eval_examples')
    if (a.lane === 'sources') {
      if (!has(r.sources_report)) need.push('sources_report')
      if (!has(r.sources_metric_user)) need.push('sources_metric_user')
    }
  }
  if (a && a.action === 'recheck') {
    let evalNeeded = false
    for (const t of (inp.targets || []).filter((t) => t && t.metric)) {
      if (t.metric === 'ratings-eval' && SHA.test(String(t.sha || ''))) {
        maddox = true
        const d = shaGet(r.deployed, String(t.sha))
        if (d === undefined) need.push(`deployed.${t.sha}`)
        if (d !== false) evalNeeded = true
      } else if (t.metric === 'sources-report' && t.source && t.pool && poolHost(t.pool) === 'maddox') {
        maddox = true
        const since = sinceOf(t)
        if (sinceReport(r, since) === null) need.push(sinceKey(since))
      }
    }
    if (evalNeeded && !has(r.ratings_eval)) need.push('ratings_eval')
  }
  // The S recheck's too_early check and every prompt's "ran at" come from it.
  if (maddox && !r.ran_at_utc) need.push('ran_at_utc')
  return [...new Set(need)]
}
// Prints true if <sha> (or the commit main carries it under, land.sh rebases) is in maddox's HEAD,
// false if not (or not on main), unknown if the sha or maddox can't be read (an empty subject would grep everything).
const deployedCmd = (sha) => `cd ${ROOT} && git fetch -q origin; if git merge-base --is-ancestor ${sha} origin/main 2>/dev/null; then s=${sha}; else subj=$(git log -1 --format=%s ${sha} 2>/dev/null) && [ -n "$subj" ] && s=$(git log -100 --format='%h %s' origin/main | grep -F -- "$subj" | head -1 | cut -d' ' -f1) || s=unknown; fi; if [ "$s" = unknown ]; then echo unknown; elif [ -z "$s" ]; then echo false; else ${MADDOX_SSH} "git -C ~/teky-maddox merge-base --is-ancestor $s HEAD"; rc=$?; if [ $rc = 0 ]; then echo true; elif [ $rc = 255 ]; then echo unknown; else echo false; fi; fi`
function reportCmds(keys) {
  const fixed = {
    ratings_eval_examples: onMaddox('ratings-eval --examples 10'),
    ratings_eval: onMaddox('ratings-eval'),
    sources_report: onMaddox('sources-report --weeks 2'),
    sources_metric_user: onMaddox('sources-metric'),
  }
  const cmds = {}
  for (const k of keys) {
    if (fixed[k]) cmds[k] = fixed[k]
    else if (k.startsWith('sources_metric_since.')) cmds[k] = onMaddox(`sources-metric --since ${k.slice('sources_metric_since.'.length)}`)
    else if (k.startsWith('deployed.')) cmds[k] = deployedCmd(k.slice('deployed.'.length))
  }
  cmds.maddox_head = `${MADDOX_SSH} 'git -C ~/teky-maddox rev-parse HEAD'`
  cmds.ran_at_utc = 'date -u +%Y-%m-%dT%H:%M:%SZ'
  return cmds
}
function fenced(text) {
  const t = String(text ?? '').replace(/\n+$/, '')
  const f = '`'.repeat(Math.max(3, ...(t.match(/`+/g) || []).map((x) => x.length + 1)))
  return `${f}\n${t}\n${f}`
}
const maddoxReport = (r, cmd, text) => `The main session ran \`teky ${cmd}\` on maddox.teky.example.com at ${r.ran_at_utc || 'an unknown time'}; its output:\n${fenced(text)}`
const NO_SSH = 'Never ssh to maddox.teky.example.com or run teky there yourself (the permission checker denies it): the main session ran its commands, and their output here is all you get. If it is cut off or not what was asked, say so in problems.'
const nowFrom = (r) => (r.ran_at_utc ? `${r.ran_at_utc} (when the main session ran the maddox commands)` : '`date -u +%Y-%m-%dT%H:%M:%SZ`')

function cPickPrompt(r) {
  const examples = typeof r.ratings_eval_examples === 'string'
  const report = examples
    ? maddoxReport(r, 'ratings-eval --examples 10', r.ratings_eval_examples)
    : `${maddoxReport(r, 'ratings-eval', r.ratings_eval)}\n--examples was refused there (that flag reaches maddox only after it lands): set used_examples=false and say so in problems.`
  return `Lane C (scoring) pick for the lane loop. Read only; edit nothing.
1. ${report}
${NO_SSH} ran=true if that output holds the band table and metric line.
2. rated: the sum of the n column. metric: the "metric:" line verbatim. table: the band table and the "by source" line verbatim.
3. candidates: where the scorer disagrees with his ratings most. One per band with its disagreements (n minus the band's agreeing count: in band high the rated no, in band low the rated yes, in middle those against its expected verdict), and one per reason theme you see in the examples' "reason:" lines (e.g. senior titles, off-field, location, salary) with the number of examples sharing it. examples: the example jobs that belong to it, verbatim (at most 10).
4. now_utc: ${nowFrom(r)}.
${SAFETY}`
}

function sPickPrompt(r) {
  return `Lane S (sources) pick for the lane loop. Read only; edit nothing.
1. The three outputs:
   - maddox.teky.example.com, per week. ${maddoxReport(r, 'sources-report --weeks 2', r.sources_report)}
   - maddox.teky.example.com, user pool. ${maddoxReport(r, 'sources-metric', r.sources_metric_user)}
   - practice harness, quinn pool: run this one yourself (read-only; agents can reach the harness): \`${onHarness('sources-metric')}\`
   The user pool's numbers come from maddox, the quinn pool's from the harness. ${NO_SSH}
2. For each source and pool, count the jobs lost on the way to "good fit on a fillable ATS" in the last 7 days and name the main cause: linking (jobs with a company but no ATS link: jobs minus company_page), polling (a fillable ATS but nothing new this week in sources-report), or queries (mostly off-fit: new far above passed and fit in sources-report). lost is that count; before is the source and pool's fillable_ats summed over its via rows (the default 7-day window is per week). rows: its rows from all three outputs, verbatim. why: one or two sentences.
3. report: the rows that matter from the three outputs, verbatim. now_utc: ${nowFrom(r)}.
${SAFETY}`
}

function cRecheckPrompt(r, sha) {
  return `Recheck a lane C scoring change on maddox.teky.example.com. Read only; edit nothing.
1. The change's commit is ${sha} (as committed in the lane worktree; land.sh rebases, so main may carry it under another sha). In ${ROOT}: \`git fetch -q origin\`; if \`git merge-base --is-ancestor ${sha} origin/main\` succeeds, landed_sha is ${sha}; else find the commit on origin/main with the same subject: \`git log -100 --format='%h %s' origin/main | grep -F -- "$(git log -1 --format=%s ${sha})"\` (landed_sha its sha; empty if none).
2. The main session checked that maddox.teky.example.com runs it${r.maddox_head ? ` (its HEAD then: ${String(r.maddox_head).trim()})` : ''}: deployed=true.
3. ${maddoxReport(r, 'ratings-eval', r.ratings_eval)}
ran=true if it holds the metric line; metric the "metric:" line verbatim, table the band table verbatim.
${NO_SSH}
${SAFETY}`
}

function sRecheckPrompt(r, t, since) {
  const step2 = poolHost(t.pool) === 'harness'
    ? `Run \`${onHarness(`sources-metric${since ? ` --since ${since}` : ''}`)}\`.`
    : `${maddoxReport(r, `sources-metric${since ? ` --since ${since}` : ''}`, sinceReport(r, since))}\n${NO_SSH}`
  return `Recheck a lane S change: read one number. Read only; edit nothing.
1. now_utc: ${poolHost(t.pool) === 'harness' ? '`date -u +%Y-%m-%dT%H:%M:%SZ`' : nowFrom(r)}.
2. ${step2}
3. From its rows for source ${t.source} in the ${t.pool} pool (summed over the via rows): jobs, company_page, fillable_ats (raw counts). window_days: the length of its "window A..B UTC" note in days (decimals fine). rows: those rows verbatim.
${SAFETY}`
}
// Practice apps' status, posting and ATS on the harness DB, read-only (python on stdin, ids as args).
const APP_FACTS_PY = `import asyncio, json, sys, uuid
from urllib.parse import urlsplit
from sqlalchemy import select
from teky.apply.adapters import adapter_for
from teky.config import get_settings
from teky.db.models import Application, Job
from teky.db.session import create_engine, create_sessionmaker
ATS = ("successfactors", "myworkdayjobs", "workday", "greenhouse", "lever", "ashby", "icims", "taleo",
       "oraclecloud", "smartrecruiters", "jobvite", "ultipro", "ukg", "adp", "paylocity", "bamboohr", "eightfold")
def ats(url):
    host = urlsplit(url or "").hostname or ""
    return next((a for a in ATS if a in host), ".".join(host.split(".")[-2:]))
async def main(ids):
    engine = create_engine(str(get_settings().database_url))
    try:
        async with create_sessionmaker(engine)() as s:
            rows = (await s.execute(select(Application.id, Application.status, Application.failure_reason,
                Job.apply_url, Job.closed_at).join(Job, Job.id == Application.job_id)
                .where(Application.id.in_(ids)))).all()
    finally:
        await engine.dispose()
    print(json.dumps([{"app_id": str(i), "status": str(getattr(st, "value", st)), "failure": f or "",
        "closed": c is not None, "adapter": adapter_for(u).name if u else "", "ats": ats(u)}
        for i, st, f, u, c in rows]))
asyncio.run(main([uuid.UUID(x) for x in sys.argv[1:]]))
`
const appFactsCmd = (ids) => `printf '%s' ${shq(APP_FACTS_PY)} | ${IN_VM()} python - ${ids.join(' ')}'"`
const closedStop = (s) => /no longer accepting|posting (is )?closed|closed posting/i.test(String(s || ''))
// lane-next passes the keys of earlier self-picks in picked_before; a candidate is skipped when one
// of them contains its stable part (e.g. "scoring band high").
const pickedBefore = (stem) => (IN.picked_before || []).some((p) => lc(p).includes(lc(stem)))
const SC_GUARDS = `Self-picked item (spec "Self-pick for S and C"): the usual review tier and critical list apply. These need Maddox's decision (return needs_decision; the lane moves on): new fetching or pacing, more LLM calls or cost, anything that reaches Quinn (his pool, preferences or Teky), bulk changes to real data.`
const MIN_RATINGS = 50
// Days of new jobs a lane S recheck counts after a land (his 11-24: a week is too slow).
const S_WINDOW_DAYS = 2

async function call(prompt, opts) {
  agentCount += 1
  try {
    return await agent(prompt, opts)
  } catch (e) {
    log(`${opts.label} ended without a report: ${short(e, 200)}`)
    return null
  }
}

const decide = (d, why) => out.needs_decision.push({ item: out.item, why, ...d })

// Every cycle ends in one ledger line: land "started" from lane-ledger.py land, or this.
async function record(entry) {
  if (PICKED) entry = { ...entry, pick: true }
  if (ACTION === 'fix-main' && entry.main_run_id === undefined) entry = { ...entry, main_run_id: IN.run_id }
  entry = withPersona(entry)
  const cmd = `${LEDGER} append ${LANE} ${barg(JSON.stringify(entry))}`
  const r = await call(
    `Run exactly this one command from ${ROOT} and report its exit status and output verbatim (tick_exit -1):\n\n${withExit(cmd)}\n\n${EXIT_NOTE} Run nothing else.`,
    { label: 'ledger', phase: 'Land', agentType: 'implementer', model: 'haiku', effort: 'low', schema: RAN },
  )
  fixExit(r)
  if (!r || r.exit !== 0) out.problems.push(`ledger line not written (${r ? r.stderr : 'agent died'}): ${cmd}`)
}

function spent() {
  return { tokens: budget.spent() - tokens0, agents: agentCount + 1 }
}

async function finish(entry) {
  if (entry) {
    const s = spent()
    await record({ ...entry, tokens: s.tokens, agents: s.agents })
  }
  out.tokens = budget.spent() - tokens0
  out.agents = agentCount
  const lines = [`${LANE} ${ACTION}: ${out.outcome}${out.item ? ` [${short(out.item, 120)}]` : ''}`]
  if (out.sha) lines.push(`sha ${out.sha}, tier ${out.tier || '-'}, land ${out.land_cmd ? 'ready (main session runs land_cmd, then after_land)' : 'not started'}${out.land_log ? ` (${out.land_log})` : ''}`)
  if (out.recheck_ids.length) lines.push(`recheck after landing: ${out.recheck_ids.join(' ')}`)
  if (out.metric) lines.push(`metric: ${out.metric}`)
  for (const t of out.tell) lines.push(`tell Maddox: ${short(t, 200)}`)
  for (const p of out.parked) lines.push(`parked: ${short(p.key, 100)} - ${short(p.why, 140)}`)
  for (const d of out.needs_decision) lines.push(`decision: ${short(d.question, 160)} -> rec: ${short(d.recommendation, 100)}`)
  for (const p of out.problems) lines.push(`problem: ${short(p, 200)}`)
  lines.push(`tokens ${out.tokens}, agents ${out.agents}`)
  out.summary = lines.slice(0, 15).join('\n')
  return out
}

async function restore(why) {
  const base = PREPARED || 'HEAD'
  const r = await call(
    `In ${WT}, undo this lane cycle's change (${why}): everything since ${base}, the worktree's head when the cycle began, committed or not.
- If \`git status --short\` shows anything or \`git log --oneline ${base}..HEAD\` lists commits, first save it all: \`mkdir -p ${PATCHES} && git add -A && git diff --cached --binary ${base} > ${PATCHES}/${TAG}-${base}-${cmdHash(out.item || why)}.patch\`; put the path in patch.
- Then \`git restore --staged .\`, \`git restore .\`, delete the untracked files and folders the cycle created (they show as ??), and if HEAD isn't ${base}, \`git reset --keep ${base}\`. Never git stash, reset --hard or clean -fdx.
Return clean=true if \`git status --short\` is then empty and HEAD is ${base}.`,
    { label: 'restore', phase: 'Fix', agentType: 'implementer', model: 'sonnet', effort: 'low', schema: RESTORE },
  )
  if (!r || !r.clean) {
    dirty = true
    out.problems.push(`restore after "${why}" left ${WT} dirty: ${r ? r.detail : 'agent died'}`)
  }
  return r && r.patch ? r.patch : ''
}

// ---------- check the args ----------
if (!/^[a-z0-9_-]+$/.test(LANE) || !CYCLES.includes(ACTION)) {
  out.outcome = 'bad_args'
  out.problems.push(`lane-cycle runs ${CYCLES.join('/')} for a lane; got lane=${JSON.stringify(A.lane)} action=${JSON.stringify(A.action)} (pause, wait and idle are the skill's)`)
  return finish(null)
}
if (ACTION === 'fix-main' && (IN.run_id === undefined || IN.run_id === null)) {
  out.outcome = 'bad_args'
  out.problems.push('fix-main without inputs.run_id: lane-next always gives one')
  return finish(null)
}
out.item = IN.failure || IN.item || null
const REPORTS = cleanReports(A.reports)
{
  const needed = neededReports(A)
  if (needed.length) {
    // Nothing touched and no ledger line: the main session runs report_cmds and starts the cycle again.
    out.outcome = 'needs_reports'
    out.needed_reports = needed
    out.report_cmds = reportCmds(needed)
    out.problems.push(`needs reports: ${needed.join(', ')}`)
    return finish(null)
  }
}

// ---------- dependabot: land-dependabot.sh makes and resets the worktree itself ----------
if (ACTION === 'dependabot') {
  phase('Prepare')
  const pr = String(IN.pr ?? '')
  if (LANE !== 'deps' || !/^[1-9]\d*$/.test(pr) || !out.item) {
    out.outcome = 'bad_args'
    out.problems.push(`dependabot needs lane deps, inputs.pr and inputs.item; got lane=${LANE} pr=${JSON.stringify(IN.pr)} item=${JSON.stringify(out.item)}`)
    return finish(null)
  }
  const prepCmd = `scripts/land-dependabot.sh --prepare-only --worktree .claude/worktrees/deps --branch ${BRANCH} --author ${shq('maddoxrjohnson <276825191+maddoxrjohnson@users.noreply.github.com>')} ${pr}`
  const countCmd = `git -C ${WT} rev-list --count origin/main..HEAD`
  const headCmd = `git -C ${WT} rev-parse --short HEAD`
  const r = await call(
    `Run exactly this command from ${ROOT} and report its exit status, stdout and stderr verbatim:\n\n${withExit(prepCmd)}\n\n${EXIT_NOTE} Only if it exited 0, then run these two and report the first's number as ahead and the second's output as head:\n\n${countCmd}\n${headCmd}\n\nOtherwise report ahead -1 and head "". Run nothing else; never run scripts/land.sh yourself.`,
    { label: 'dependabot prepare', phase: 'Prepare', agentType: 'implementer', model: 'haiku', effort: 'low', schema: DEPS_PREP },
  )
  if (!r) {
    out.outcome = 'prepare_unknown'
    out.problems.push(`prepare agent died; nothing recorded, so lane-next offers #${pr} again: ${prepCmd}`)
    return finish(null)
  }
  if (r.exit === 3) {
    // gh or a fetch failing: nothing recorded, so the next tick tries the same item again.
    out.outcome = 'prepare_retry'
    out.problems.push(`land-dependabot.sh exited 3 (may pass): ${short(r.stderr, 300)}`)
    return finish(null)
  }
  if (r.exit === 4) {
    // The deps worktree is dirty, not a worktree, or has commits of its own: only he sorts that out.
    out.outcome = 'worktree_problem'
    const why = `deps worktree problem: ${short(r.stderr, 200)}`
    decide({ question: `${WT} blocks Dependabot PR #${pr}: ${short(r.stderr, 200)}`, options: ['Remove the worktree so the next cycle starts over', 'Land its commits by hand first'], recommendation: `look at git -C ${WT} status and log origin/main..HEAD; remove the worktree if nothing there is wanted, then resume deps` }, 'worktree problem')
    return finish({ action: 'pause', item: out.item, why })
  }
  fixExit(r)
  if (r.exit !== 0) {
    // 1: a rebase conflict, which Dependabot rebases away, and that new push is a new item.
    // 2 (or anything else): refused, as not open, moved or not Dependabot's.
    out.outcome = r.exit === 1 ? 'conflict' : 'prepare_refused'
    out.problems.push(`land-dependabot.sh exited ${r.exit}: ${short(r.stderr, 300)}`)
    return finish({ action: 'dependabot', item: out.item, land: null, outcome: out.outcome, why: short(r.stderr, 200) })
  }
  const lines = String(r.stdout || '').trim().split('\n')
  const path = lines[lines.length - 1].trim()
  if (path !== WT && path !== '.claude/worktrees/deps') out.problems.push(`land-dependabot.sh printed ${path}, not ${WT}`)
  if (r.ahead === 0 && /is already on main/.test(String(r.stderr || ''))) {
    const closeCmd = `gh pr close ${pr} --comment ${shq('Already on main; nothing to land.')} --delete-branch`
    const c = await call(
      `Run exactly this command from ${ROOT} and report its exit status and output verbatim (tick_exit -1):\n\n${withExit(closeCmd)}\n\n${EXIT_NOTE} Run nothing else.`,
      { label: 'close PR', phase: 'Land', agentType: 'implementer', model: 'haiku', effort: 'low', schema: RAN },
    )
    fixExit(c)
    if (!c || c.exit !== 0) out.problems.push(`PR #${pr} is already on main but wasn't closed (${c ? short(c.stderr, 200) : 'agent died'}): close it by hand`)
    out.outcome = 'already_on_main'
    return finish({ action: 'dependabot', item: out.item, land: null, outcome: out.outcome })
  }
  if (!(r.ahead > 0) || !r.head) {
    out.outcome = 'prepare_unknown'
    out.problems.push(`couldn't read ${WT} after the prepare (ahead ${r.ahead}, head ${JSON.stringify(r.head)}); nothing recorded`)
    return finish(null)
  }
  PREPARED = r.head
  await land({ action: 'dependabot', item: out.item, sha: r.head }, [], null, null)
  return finish(null)
}

// ---------- recheck: no worktree, no code ----------
if (ACTION === 'recheck') {
  phase('Recheck')
  const ids = IN.recheck_ids || []
  const targets = IN.targets || []
  // S/C: a number on maddox or the harness, not a practice run.
  if (targets.some((t) => t && t.metric)) return recheckTargets(targets.filter((t) => t && t.metric))
  if (!IN.command || !ids.length) {
    out.outcome = 'recheck_nothing_to_run'
    return finish({ action: 'recheck', item: null, land: null, outcome: out.outcome })
  }
  const cmdRe = PERSONA ? /^scripts\/practice\.sh --remote --persona quinn run --n 0( --recheck [A-Za-z0-9-]+)+$/ : /^scripts\/practice\.sh --remote run --n 0( --recheck [A-Za-z0-9-]+)+$/
  if (!cmdRe.test(IN.command)) {
    out.outcome = 'bad_args'
    out.problems.push(`unexpected recheck command: ${IN.command}`)
    return finish(null)
  }
  const rc = await call(
    `Recheck applications on the practice harness after a lane change landed. Work in ${ROOT}.
1. Run \`${IN.command}\` (it copies the harness's var/practice back into ${ROOT}/${PDIR()}). ${detached(IN.command, `${ROOT}/var/logs/practice-remote-recheck-${TAG}${PERSONA ? `-quinn-${cmdHash(ids.join(' '))}` : ''}${(IN.shas || []).length ? `-${IN.shas.join('-')}` : ''}.log`, '10-40')} A non-zero exit or a limit message is fine to report; don't retry.
2. Read ${ROOT}/${PDIR()}/backlog.json and scoreboard.md. For each app ${ids.join(', ')}: its status (from the log's per-app lines; withdrawn if the run skipped it as withdrawn), the cluster keys (adapter | reason | label) whose application_ids contain it now, and closed=true if the run found its posting no longer accepting applications.
Do not read traces or code; edit nothing. ${SAFETY}`,
    { label: 'recheck', phase: 'Recheck', agentType: 'verifier', model: 'sonnet', effort: 'low', schema: RECHECK },
  )
  if (!rc || !rc.ran) {
    out.outcome = 'recheck_failed'
    out.problems.push(`recheck didn't run: ${rc ? rc.problems : 'agent died'}`)
    // No line: lane-next offers the recheck again next tick.
    return finish(null)
  }
  // Lane metric: how many of the landed new work's target stops are gone from their apps.
  // A withdrawn app or a closed posting can't show whether the stop went: out of both counts.
  const uninformative = rc.apps.filter((a) => lc(a.status) === 'withdrawn' || a.closed || a.stops.some(closedStop))
  const skip = new Set(uninformative.map((a) => a.app_id))
  const stopsOf = Object.fromEntries(rc.apps.filter((a) => a.status && a.status !== 'not_run' && !skip.has(a.app_id)).map((a) => [a.app_id, a.stops.map(lc)]))
  let gone = 0
  let measured = 0
  const notes = []
  if (uninformative.length) notes.push(`uninformative: ${uninformative.map((a) => `${a.app_id.slice(0, 8)} ${a.closed || a.stops.some(closedStop) ? 'closed' : 'withdrawn'}`).join(', ')}`)
  for (const t of targets) {
    const apps = (t.recheck_ids || []).filter((i) => stopsOf[i])
    if (!apps.length) continue
    measured += 1
    // Match on reason | label only: a fix can change which adapter claims the app (generic →
    // successfactors), and the stop under the new adapter is the same stop, not a gone one.
    const still = apps.filter((i) => stillStopped(stopsOf[i], t.item))
    if (!still.length) gone += 1
    notes.push(`${short(t.item, 60)}: ${still.length ? `still on ${still.map((i) => i.slice(0, 8)).join(',')}` : 'gone'}`)
  }
  out.metric = measured ? `${gone} of ${measured} target stops gone (${notes.join('; ')})` : `no target measured${notes.length ? ` (${notes.join('; ')})` : ''}`
  out.outcome = 'rechecked'
  for (const a of rc.apps) log(`${a.app_id.slice(0, 8)} ${a.status}: ${a.stops.slice(0, 3).join(' / ')}`)
  if (rc.problems) out.problems.push(`recheck: ${rc.problems}`)
  const entry = { action: 'recheck', item: null, land: null, outcome: out.outcome }
  if (measured) Object.assign(entry, { metric_before: 0, metric_after: gone })
  if (uninformative.length) entry.why = short(out.metric, 300)
  return finish(entry)
}

// ---------- Prepare the worktree ----------
phase('Prepare')
const prepSteps = {
  new: `the branch must have nothing unlanded: if \`git log --oneline origin/main..HEAD\` lists commits that \`git cherry origin/main HEAD\` marks "+", stop (ready=false, list them). Otherwise bring it to origin/main: \`git merge --ff-only origin/main\`, or if that fails because every commit is already in main ("-" in git cherry), \`git reset --keep origin/main\`.`,
  flake: 'same as for new work: nothing unlanded, then bring it to origin/main.',
  'fix-failure': `leave the branch where it is: it holds the failed land's commits (${(IN.commits || []).map((c) => `${String(c.sha || '').slice(0, 8)} ${c.subject || ''}`).join('; ') || 'see git log origin/main..HEAD'}). Check those commits are there.`,
  reland: 'leave the branch where it is: its commits are what lands.',
  'fix-main': `a fix to main lands alone (land.sh --fix lands the whole branch), so it starts from origin/main. If \`git log origin/main..HEAD\` lists commits: if they are only an earlier failed fix of main (${IN.last_fix && IN.last_fix.sha ? `the lane's failed land was ${IN.last_fix.sha}` : 'check the lane ledger for an earlier fix-main line'}), drop them with \`git reset --keep origin/main\`; otherwise move them aside with \`git branch ${BRANCH}-held-$(git rev-parse --short HEAD) HEAD\` (never -f; if that branch exists at another sha, stop: ready=false) and set held_branch to its name, then \`git reset --keep origin/main\`. Then make sure HEAD == origin/main.`,
}
const prep = await call(
  `Prepare the lane worktree for a ${ACTION} cycle. ${WHERE}
1. \`git -C ${ROOT} fetch -q origin\`.
2. If ${WT} doesn't exist: if branch ${BRANCH} exists, \`git -C ${ROOT} worktree add ${WT} ${BRANCH}\`; else \`git -C ${ROOT} worktree add -b ${BRANCH} ${WT} origin/main\`. Then \`cd ${WT}/backend && uv sync\`, and \`pnpm install --frozen-lockfile\` in ${WT}/web and ${WT}/extension.
3. In ${WT}: \`git symbolic-ref --short HEAD\` must be ${BRANCH} and \`git status --short\` must be empty; if not, stop: ready=false with the output (change nothing).
4. ${prepSteps[ACTION]}
5. If ${WT}/backend/.venv is missing run \`uv sync\` there; if web/node_modules or extension/node_modules is missing run \`pnpm install --frozen-lockfile\` there.
Last, run \`git -C ${WT} rev-parse --short HEAD\` on its own and wait for its output; only in a later turn return ready, that sha as head (never a placeholder) and any problem. ${SAFETY}`,
  { label: 'prepare', phase: 'Prepare', agentType: 'implementer', model: 'sonnet', effort: 'low', schema: PREP },
)
if (!prep || !prep.ready) {
  out.outcome = 'not_ready'
  out.problems.push(`prepare: ${prep ? prep.problems : 'agent died'}`)
  // No line: nothing ran, so lane-next routes the same cycle again once the worktree is fixed.
  return finish(null)
}
// Agents have answered in the same turn as their last command, before its output, with head "pending".
if (!/^[0-9a-f]{7,40}$/.test(String(prep.head || ''))) {
  const h = await call(
    `Run exactly \`git -C ${WT} rev-parse --short HEAD\` and wait for its output, then report it as head. Run nothing else.`,
    { label: 'prepare-head', phase: 'Prepare', agentType: 'implementer', model: 'haiku', effort: 'low', schema: PREP },
  )
  if (h && /^[0-9a-f]{7,40}$/.test(String(h.head || ''))) prep.head = h.head
}
if (!/^[0-9a-f]{7,40}$/.test(String(prep.head || ''))) {
  out.outcome = 'not_ready'
  out.problems.push(`prepare reported no usable head sha (${JSON.stringify(prep.head)})`)
  return finish(null)
}
PREPARED = prep.head
if (prep.held_branch) out.problems.push(`fix-main moved the lane's unlanded commits to ${prep.held_branch}: land them after main is green; until then their ledger line's recheck means nothing`)

// ---------- reland: straight to the land ----------
if (ACTION === 'reland') {
  await land({ action: 'reland', item: out.item, sha: prep.head }, IN.land_args || [], null, null)
  return finish(null)
}

// ---------- a land that failed to rebase: rebase by hand, no new commit ----------
// The fix path measures the change from the prepared head; after a rebase that would take in all of
// main's new commits (and the commit step would squash them), so a rebase gets its own path.
if (ACTION === 'fix-failure' && IN.reason === 'rebase') {
  phase('Fix')
  const UNDO = {
    type: 'object',
    properties: { clean: { type: 'boolean' }, head: { type: 'string' }, detail: { type: 'string' } },
    required: ['clean', 'head', 'detail'],
  }
  const undo = async (why) => {
    const u = await call(
      `In ${WT}: undo a hand rebase (${why}). If a rebase is in progress, \`git rebase --abort\`. If \`git status --short\` lists tracked changes, \`git restore --staged . && git restore .\`; delete untracked files the rebase step made (??). Then, if HEAD isn't ${PREPARED}, \`git reset --keep ${PREPARED}\`. Return clean (status empty), head (short sha of HEAD) and one line of what you did. Never stash, reset --hard or clean -fdx.`,
      { label: 'rebase-undo', phase: 'Review', agentType: 'implementer', model: 'haiku', effort: 'low', schema: UNDO },
    )
    if (!u || !u.clean || !String(PREPARED).startsWith(String(u.head || '').slice(0, 7)) || !u.head) {
      decide({ question: `Undoing the hand rebase of ${BRANCH} left ${WT} at ${u ? u.head : '?'} (${u ? (u.clean ? 'clean' : 'dirty') : 'agent died'}), not ${PREPARED}: put it back by hand`, options: ['Reset it to ' + PREPARED, 'Drop the branch'], recommendation: `git -C ${WT} reset --keep ${PREPARED} once the tree is clean` }, 'rebase undo failed')
    }
  }
  const REBASE = {
    type: 'object',
    properties: {
      status: { type: 'string', enum: ['done', 'failed'] },
      summary: { type: 'string', description: 'which files conflicted and how each was resolved' },
      conflicted_files: { type: 'array', items: { type: 'string' } },
      tests: { type: 'string' },
      head: { type: 'string' },
    },
    required: ['status', 'summary', 'conflicted_files', 'tests'],
  }
  const rb = await call(
    `Lane ${LANE}: its land failed because ${BRANCH} doesn't rebase cleanly on origin/main. ${WHERE}
Commits on the branch: ${(IN.commits || []).map((c) => `${c.sha} ${c.subject}`).join('; ') || `see git log origin/main..HEAD`}. Land log: ${IN.log || '?'}.
1. \`git fetch -q origin && git rebase origin/main\`. Resolve each conflict keeping both sides' intent: main's new code stays exactly as main has it, the branch's change is re-applied on top. Never drop a branch commit, never \`--skip\`, never add a commit, never \`git rebase -i\`. \`git add\` the resolved files and \`git rebase --continue\` (GIT_EDITOR=true).
2. Check: \`git log --oneline origin/main..HEAD\` lists the same commit subjects as before, \`git merge-base --is-ancestor origin/main HEAD\` succeeds, and \`git diff origin/main..HEAD --stat\` touches only files the branch's commits touched.
3. Run only the tests covering the conflicted files (targeted, a minute or two; CI runs the rest).
Return head: the short sha of HEAD after the rebase.
If you can't resolve it cleanly, \`git rebase --abort\` and return failed with why.
${SAFETY}`,
    { label: 'rebase', phase: 'Fix', agentType: 'implementer', model: 'sonnet', effort: 'high', schema: REBASE },
  )
  if (!rb || rb.status !== 'done') {
    await undo('the rebase failed')
    out.outcome = 'fix_failed'
    out.parked.push({ key: out.item, why: `rebase by hand failed: ${short(rb ? rb.summary : 'agent died', 200)}` })
    return finish({ action: ACTION, item: out.item, land: null, outcome: out.outcome, why: short(rb ? rb.summary : 'rebase agent died', 300) })
  }
  phase('Review')
  const n = (IN.commits || []).length || 1
  // Hard checks, not the resolver's word: no rebase left in progress, the branch's commit count
  // kept, main an ancestor; and whether the resolution changed the patch.
  const CHECK = {
    type: 'object',
    properties: {
      in_progress: { type: 'boolean' },
      count: { type: 'integer' },
      ancestor: { type: 'boolean' },
      patch_before: { type: 'string' },
      patch_after: { type: 'string' },
    },
    required: ['in_progress', 'count', 'ancestor', 'patch_before', 'patch_after'],
  }
  const ck = await call(
    `In ${WT}, run these and report each result verbatim. Change nothing.
in_progress: true if \`test -d "$(git rev-parse --git-path rebase-merge)" -o -d "$(git rev-parse --git-path rebase-apply)"\` succeeds.
count: \`git rev-list --count origin/main..HEAD\`.
ancestor: true if \`git merge-base --is-ancestor origin/main HEAD\` succeeds.
patch_before: \`git diff $(git merge-base origin/main ${PREPARED}) ${PREPARED} | git patch-id --stable | cut -d' ' -f1\`.
patch_after: \`git diff origin/main HEAD | git patch-id --stable | cut -d' ' -f1\`.`,
    { label: 'rebase-check', phase: 'Review', agentType: 'implementer', model: 'haiku', effort: 'low', schema: CHECK },
  )
  if (!ck || ck.in_progress || !ck.ancestor || ck.count !== n) {
    await undo('the rebase checks failed')
    const why = ck ? `rebase checks: in_progress=${ck.in_progress}, ancestor=${ck.ancestor}, ${ck.count} commits (want ${n})` : 'rebase check agent died'
    out.outcome = 'fix_failed'
    out.parked.push({ key: out.item, why })
    return finish({ action: ACTION, item: out.item, land: null, outcome: out.outcome, why })
  }
  const samePatch = ck.patch_before && ck.patch_before === ck.patch_after
  // land.sh only fails a rebase on a conflict, so a hand rebase always had one: always reviewed.
  out.tier = 'review'
  const rv = await call(
    `Review a rebase in ${WT}: ${BRANCH} was rebased onto origin/main by hand after conflicts in ${rb.conflicted_files.join(', ') || '(none reported by the resolver; find them)'}. Resolver's summary: ${rb.summary}. The branch before the rebase was ${PREPARED}. ${samePatch ? 'Its patch-id is unchanged by the rebase.' : 'Its patch-id CHANGED: the resolution altered the change; check each difference.'}
Compare \`git range-diff origin/main ${PREPARED} HEAD\` (and \`git diff ${PREPARED}~${n} ${PREPARED}\` against \`git diff origin/main..HEAD\`): the rebased change must be the same change, re-applied without dropping or reverting anything of main's (check main's side of every conflicted file is intact). Also check \`git diff origin/main..HEAD\` for correctness. Blocking only for real problems (path:line).`,
    { label: 'review', phase: 'Review', agentType: 'reviewer', model: 'opus', schema: REVIEW },
  )
  if (!rv || rv.blocking.length || rv.tos_flags.length) {
    await undo('rejected in review')
    const left = rv ? [...rv.blocking, ...rv.tos_flags] : ['reviewer died']
    decide({ question: `The hand rebase of ${BRANCH} was rejected in review: ${left.join('; ')}`, options: ['Rebase it yourself', 'Drop the branch'], recommendation: 'Rebase it by hand in a session with the findings.' }, 'rebase blocked in review')
    out.outcome = 'review_blocked'
    return finish({ action: ACTION, item: out.item, land: null, outcome: out.outcome, why: 'rebase blocked in review' })
  }
  if (rv.nonblocking.length) out.problems.push(`review, non-blocking: ${rv.nonblocking.map((x) => short(x, 160)).join(' | ')}`)
  await land({ action: ACTION, item: out.item, sha: rb.head || null, tier: out.tier }, IN.land_args || [], null, null)
  return finish(null)
}

// ---------- work items ----------
// Each item is {key, kind?, app_ids, traces, text}: a backlog cluster (lane A), a queue item (S/C), a
// failing land, red main or a flaky test.
let items = []
if (ACTION === 'new' && (LANE === 'scoring' || LANE === 'sources') && IN.pick && !IN.item) {
  PICKED = true
  items = LANE === 'scoring' ? await pickLaneC() : await pickLaneS()
  if (items === null) {
    // needs_ratings, or the pick couldn't run: the outcome and the line say which.
    return finish({ action: 'new', item: null, land: null, outcome: out.outcome, why: short([...out.tell, ...out.problems].join('; '), 300) })
  }
} else if (ACTION === 'new' && LANE === 'access' && !IN.direct) {
  items = PERSONA ? await pickLaneAQuinn() : await pickLaneA()
  if (items === null) {
    // A harness run pick started is still going: diagnosing now would ignore what it finds. The
    // main session waits for its .exit and reruns the cycle, which reads the refreshed backlog.
    out.outcome = 'still_running'
    return finish(null)
  }
} else if (ACTION === 'new') {
  if (!IN.item) {
    out.outcome = 'no_item'
    out.problems.push(`new work for ${LANE} needs a queue item`)
    return finish(null)
  }
  // A lane A "[direct]" item is a feature or follow-up no backlog cluster matches: no cluster pick.
  items = [{ key: IN.item, queue: IN.item, app_ids: [], traces: [], text: `Queue item for lane ${LANE} (.notes/lanes/${LANE}-queue.md${IN.direct ? ', direct: not a backlog cluster' : ''}): ${IN.item}` }]
} else if (ACTION === 'flake') {
  items = [{ key: IN.item, app_ids: [], traces: [], text: `Flaky test ${IN.item}: it failed ${IN.count} times in CI and passed on rerun (land-status flakes). Make it deterministic. Never weaken what it asserts, skip it, or add a retry; find why it is order-, time- or load-dependent and fix that (in the test, or in the code if the code is what races).` }]
} else if (ACTION === 'fix-failure') {
  items = [{
    key: IN.failure,
    app_ids: [],
    traces: [],
    text: `The lane's land failed (${IN.reason}) on ${IN.sha}; CI run ${IN.run_url || '?'}; land log ${IN.log || '?'}.
Failing tests: ${(IN.failed_tests || []).join(', ') || '(none parsed: read the log)'}
Attribution: ${(IN.attribution || []).map((a) => `${a.test}: ${a.label}`).join('; ') || '-'}
Commits on the branch: ${(IN.commits || []).map((c) => `${c.sha} ${c.subject}`).join('; ')}
Log tail:
${(IN.log_tail || []).slice(-40).join('\n')}
Fix the change so CI passes, as one change on top of the branch's commits (the cycle commits it; don't rewrite those commits). If the failing test is right and the change is wrong, fix the change; if the test asserted old behaviour the change deliberately altered, update the test and say why in the summary.`,
  }]
} else if (ACTION === 'fix-main') {
  items = [{
    key: IN.failure,
    app_ids: [],
    traces: [],
    text: `main is red. Run ${IN.run_url || IN.run_id}. Failing tests: ${(IN.failing_tests || []).join(', ') || '(none parsed)'}.
Read the failure with \`gh run view ${IN.run_id} --log-failed | tail -200\` (or \`gh api repos/maddoxrjohnson/teky/actions/runs/${IN.run_id}/jobs\`). Find which commit on main broke it (\`git log origin/main\`) and fix main with one change, nothing else in it (the cycle commits it).${IN.last_fix ? `\nThe lane's own last land also failed: ${JSON.stringify(IN.last_fix).slice(0, 1500)}` : ''}`,
  }]
}
const endOutcome = () => (out.outcome !== 'nothing' ? out.outcome : PICKED && out.needs_decision.length ? 'decision' : 'nothing_fixable')
if (!items.length) {
  out.outcome = endOutcome()
  return finish({ action: ACTION, item: null, land: null, outcome: out.outcome, why: short(out.problems.join('; '), 300) })
}

let diagnoses = 0
let fixItems = 0
for (const it of items) {
  if (fixItems >= MAX_FIX_ITEMS || diagnoses >= MAX_DIAGNOSES) break
  out.item = it.key
  const done = await work(it)
  if (done === 'landed' || done === 'stop') return finish(null)
  if (done === 'tried') fixItems += 1
  if (dirty) break
}
if (items.length > diagnoses) log(`left for later: ${items.slice(diagnoses).map((i) => short(i.key, 60)).join('; ')}`)
out.outcome = endOutcome()
return finish({ action: ACTION, item: out.item, land: null, outcome: out.outcome, why: short([...out.parked.map((p) => p.why), ...out.problems].join('; '), 300) })

// ---------- lane A pick ----------
// Quinn's lane A pick: seed his hosted fixable stops' jobs into his harness, then the usual pick on
// his backlog with those stops as focus. Nothing fixable on his Teky: Maddox's pick, no persona.
async function pickLaneAQuinn() {
  const stops = A.quinn_stops
  const FIXABLE = ['mechanical', 'link_miss', 'answerable']
  const fixable = ((stops && stops.clusters) || []).filter((c) => FIXABLE.includes(c.kind)).sort((a, b) => (b.count || 0) - (a.count || 0))
  if (!fixable.length) {
    log(stops && (stops.clusters || []).length ? 'Quinn: no fixable stops' : 'Quinn: no stops yet')
    PERSONA = null
    return pickLaneA()
  }
  const jobs = []
  const urls = new Set()
  for (const j of fixable.flatMap((c) => c.jobs || [])) {
    if (!j || !j.apply_url || j.closed || urls.has(j.apply_url)) continue
    urls.add(j.apply_url)
    jobs.push(j)
  }
  // The agent retypes the payload: keep it short, biggest clusters first.
  jobs.splice(20)
  let seeded = false
  if (jobs.length) {
    phase('Pick')
    const cmd = `printf '%s' ${b64(JSON.stringify(jobs))} | base64 -d | ${PRACTICE()} seed`
    const r = fixExit(await call(
      `Run exactly this one command from ${ROOT} and report its exit status and output verbatim (tick_exit -1):\n\n${withExit(cmd)}\n\n${EXIT_NOTE} Run nothing else.`,
      { label: 'seed-quinn', phase: 'Pick', agentType: 'implementer', model: 'haiku', effort: 'low', schema: RAN },
    ))
    // Seeding is idempotent: a failed seed still leaves whatever his harness backlog already has.
    if (!r || r.exit !== 0) out.problems.push(`Quinn seed failed (${r ? short(r.stderr || r.stdout, 200) : 'agent died'}); picking from his backlog as is`)
    else seeded = true
  }
  // The label is the page's own text; the reason part is reworded on every run.
  const hosted = fixable.map((c) => String(c.key || '').split(' | ')[2] || '').filter(Boolean)
  // Seeded jobs reach his backlog only through a run.
  return pickLaneA({ focus: hosted, hosted, runFirst: seeded })
}

async function pickLaneA(opts = {}) {
  phase('Pick')
  // A lane A queue item is a cluster-key substring to try first.
  const focus = [...(opts.focus || []), ...(A.focus || []), ...(IN.item ? [IN.item] : [])]
  const exclude = A.exclude || []
  const P = PDIR()
  const dirArg = PERSONA ? ` ${P}` : ''
  const runCmd = `${PRACTICE()} run --n 8`
  // His call 11-24: parked and skip clusters are dropped by a script before ranking, not by the
  // pick agent reading parked.md (its paraphrased lines kept letting honest stops through).
  const FILTER = `python3 .claude/workflows/pick_filter.py ${shq(JSON.stringify(exclude))}${PERSONA ? ` . ${P}` : ''}`
  const pick = await call(
    `Lane A (forms) pick for the lane loop. Work in ${ROOT}; edit nothing except logs.
1. Read the headline line of ${ROOT}/${P}/scoreboard.md. Run \`cd ${ROOT} && ${FILTER}\`: it drops parked, open-decision, guidance-skip, excluded and recently failed clusters from ${P}/backlog.json (the harness's copy, written back by the last \`practice.sh --remote\` run), writes the rest to ${P}/pick-backlog.json and prints {"kept", "dropped": {reason: [keys]}}. Put kept in filter_kept and every dropped key, exactly as printed, in filter_dropped.
2. Pick ONLY from ${P}/pick-backlog.json. Never add back a cluster the filter dropped, whatever parked.md or guidance.json seem to say; never edit parked.md, guidance.json or decisions.md.
3. Count fixable clusters left (kind mechanical, link_miss, answerable). ${opts.runFirst ? 'Jobs were just seeded, so whatever the count, run' : 'If fewer than 3, run'} fresh picks on the harness first: \`${runCmd}\`. ${detached(runCmd, `${ROOT}/var/logs/practice-remote-${TAG}${PERSONA ? '-quinn' : ''}.log`, '12-40')} Then rerun the filter command and reread pick-backlog.json. Don't retry a failed run.
4. \`cd ${ROOT} && python3 .claude/workflows/near_review.py "$(python3 -c 'import json; print(json.dumps([k for g in json.load(open(".notes/refine/guidance.json")) for k in g["keys"]]))')" ${shq(JSON.stringify(exclude))}${dirArg}\` → {key: near_review}; \`python3 .claude/workflows/stale.py${dirArg}\` → {key: {stale}} (true if missing).
5. Return, without duplicates: every remaining cluster whose key or label contains one of ${JSON.stringify(focus)} (case-insensitive); every one with an empty label and count >= 2; then the biggest mechanical and link_miss clusters by count (ties by near_review), up to 12; then answerable clusters by count, up to 4; plus personal/policy clusters (up to 5). Set decided=true on a cluster whose key contains one of the "keys" in .notes/refine/guidance.json (Maddox already said how to handle it). Copy application_ids (full 36-character UUIDs; expand 8-character prefixes from directory names in var/artifacts/applications/ or the backlog) and traces (paths on the harness VM) from each row.
6. closed_ids: every application id in any backlog.json row (the unfiltered file; returned or not) whose reason says the posting is no longer accepting applications.
${SAFETY}`,
    { label: 'pick', phase: 'Pick', agentType: 'verifier', model: 'sonnet', effort: 'low', schema: PICK },
  )
  if (!pick) {
    out.problems.push('pick agent died')
    return []
  }
  if (pick.problems) out.problems.push(`pick: ${pick.problems}`)
  if (/still running:/.test(pick.problems || '')) return null
  log(`pick: ${pick.headline}; ${pick.clusters.length} clusters`)
  if (typeof pick.filter_kept !== 'number' || !Array.isArray(pick.filter_dropped)) {
    out.problems.push('pick: no pick_filter.py result; its picks are not double-checked')
  }
  // Belt and braces: a cluster the filter dropped never reaches diagnosis, even if the agent returns it.
  const head = (k) => lc(k).slice(0, 80)
  const droppedKeys = new Set((pick.filter_dropped || []).map(head))
  const slipped = pick.clusters.filter((c) => droppedKeys.has(head(c.key)))
  if (slipped.length) out.problems.push(`pick returned ${slipped.length} filtered cluster(s); dropped again: ${slipped.map((c) => short(c.key, 50)).join('; ')}`)
  pick.clusters = pick.clusters.filter((c) => !droppedKeys.has(head(c.key)))
  log(`pick filter: kept ${pick.filter_kept ?? '?'}; dropped ${droppedKeys.size}`)
  if (opts.hosted) {
    const seen = [...pick.clusters.flatMap((c) => [c.key, c.label]), ...(pick.filter_dropped || [])].map(lc)
    const missing = opts.hosted.filter((f) => !seen.some((k) => k.includes(lc(f))))
    if (missing.length) log(`unreproduced: ${missing.map((f) => short(f, 60)).join('; ')}`)
  }
  const ORDER = { mechanical: 0, link_miss: 1, answerable: 2 }
  const focused = (c) => focus.some((f) => lc(c.key).includes(lc(f)) || lc(c.label).includes(lc(f)))
  const decided = (c) => !!c.decided
  const gate = (c) => !c.label && c.count >= 2
  const signIn = (c) => /sign.?in|log.?in|account/i.test(c.key)
  const unblocks = (c) => (gate(c) ? c.count : c.near_review || 0)
  for (const c of pick.clusters.filter((c) => !(c.kind in ORDER) && !decided(c) && !focused(c))) {
    out.parked.push({ key: c.key, why: `${c.kind} stop (${c.count} apps): needs his answer or policy, not a fix` })
  }
  let picks = pick.clusters
    .filter((c) => c.kind in ORDER || decided(c) || focused(c))
    .sort((a, b) =>
      focused(b) - focused(a)
      || (gate(b) && signIn(b)) - (gate(a) && signIn(a))
      // His call 11-23: near_review first kept choosing one-app answerable stops that were honest
      // stops, while 6-app mechanical clusters never came up. Mechanical first, then size.
      || (ORDER[a.kind] ?? 2) - (ORDER[b.kind] ?? 2)
      || b.count - a.count
      || unblocks(b) - unblocks(a))
    .slice(0, MAX_DIAGNOSES)
  // A stale pick (all its apps filled before the newest fill-code commit on main) may already be
  // fixed: one harness recheck of up to three of them before any diagnosis.
  const stale = picks.filter((c) => c.stale && UUID.test(c.application_ids[0] || '')).slice(0, MAX_STALE_RECHECKS)
  // A rerun after a stale recheck re-picks with fresh judgement and would find other stale
  // clusters every time, so one stale recheck per tick: the skill passes stale_done on the rerun.
  if (stale.length && A.stale_done) {
    out.problems.push(`stale recheck already ran this tick (${A.stale_done}); diagnosing ${stale.length} stale pick(s) as is`)
  } else if (stale.length) {
    const ids = [...new Set(stale.map((c) => c.application_ids[0]))].filter((i) => UUID.test(i))
    const staleCmd = `${PRACTICE()} run --n 0 ${ids.map((i) => `--recheck ${i}`).join(' ')}`
    const rc = await call(
      `Recheck these applications on the practice harness before anyone diagnoses their stop; it may already be fixed on main. Work in ${ROOT}.
1. Run \`${staleCmd}\`. ${detached(staleCmd, `${ROOT}/var/logs/practice-remote-stale-${TAG}${PERSONA ? `-quinn-${cmdHash(ids.join(' '))}` : ''}.log`, '10-40')}
2. Read ${ROOT}/${P}/backlog.json: for each app, its status and the cluster keys whose application_ids contain it now.
Edit nothing. ${SAFETY}`,
      { label: 'stale-recheck', phase: 'Pick', agentType: 'verifier', model: 'sonnet', effort: 'low', schema: RECHECK },
    )
    if (rc && rc.ran) {
      const stopsOf = Object.fromEntries(rc.apps.filter((a) => a.status && a.status !== 'not_run').map((a) => [a.app_id, a.stops.map(lc)]))
      picks = picks.filter((c) => {
        const id = c.application_ids[0]
        if (!stale.includes(c) || !stopsOf[id] || stopsOf[id].includes(lc(c.key))) return true
        log(`already fixed on main: ${short(c.key, 80)} (${id.slice(0, 8)})`)
        return false
      })
    } else if (rc && /still running:/.test(rc.problems || '')) {
      out.problems.push(`stale recheck: ${rc.problems}`)
      return null
    } else {
      out.problems.push(`stale recheck didn't run (${rc ? rc.problems : 'agent died'}); diagnosing as is`)
    }
  }
  // Recheck ids that can show the fix worked: not withdrawn, posting open, same adapter as the cluster.
  const closedIds = new Set(pick.closed_ids || [])
  const facts = await appFacts([...new Set(picks.flatMap((c) => c.application_ids))].filter((i) => UUID.test(i) && !closedIds.has(i)))
  return picks.map((c) => ({
    key: c.key,
    queue: IN.item && (lc(c.key).includes(lc(IN.item)) || lc(c.label).includes(lc(IN.item))) ? IN.item : null,
    kind: c.kind,
    app_ids: c.application_ids,
    recheckable: recheckable(c, facts, closedIds),
    facts,
    traces: c.traces || [],
    text: `Practice-run stop cluster from the harness backlog: ${JSON.stringify(c)}`,
  }))
}

// {app_id: facts} from the harness DB, or null when the query didn't run.
async function appFacts(ids) {
  if (!ids.length) return {}
  const r = await call(
    `Run exactly this one read-only command from ${ROOT} (it prints a JSON list) and return its entries as apps, verbatim:\n\n${appFactsCmd(ids)}\n\nRun nothing else; edit nothing. If it fails, ran=false with the error in problems.`,
    { label: 'app-facts', phase: 'Pick', agentType: 'implementer', model: 'haiku', effort: 'low', schema: APP_FACTS },
  )
  if (!r || !r.ran) {
    out.problems.push(`app facts query didn't run (${r ? short(r.problems, 160) : 'agent died'}): recheck ids filtered on closed postings only`)
    return null
  }
  return Object.fromEntries(r.apps.map((a) => [a.app_id, a]))
}

function recheckable(c, facts, closedIds) {
  return c.application_ids.filter((i) => {
    if (!UUID.test(i) || closedIds.has(i)) return false
    const f = facts && facts[i]
    if (!f) return true
    if (lc(f.status) === 'withdrawn' || f.closed || closedStop(f.failure)) return false
    return !f.adapter || !c.adapter || lc(f.adapter) === lc(c.adapter)
  })
}

// Up to three recheck ids, on the same ATS as the app the diagnosis read when that is known (a
// generic cluster can mix SuccessFactors and Greenhouse-embed pages).
function recheckIds(it, d) {
  let ids = it.recheckable || it.app_ids.filter((i) => UUID.test(i))
  const seen = d && d.diagnosed_app_id && it.facts && it.facts[d.diagnosed_app_id]
  if (seen) ids = ids.filter((i) => !it.facts[i] || it.facts[i].ats === seen.ats)
  const dropped = it.app_ids.filter((i) => UUID.test(i) && !ids.includes(i))
  if (dropped.length) log(`recheck ids: left out ${dropped.map((i) => i.slice(0, 8)).join(' ')} (withdrawn, closed or another ATS)`)
  return ids.slice(0, 3)
}

// ---------- lane C and S self-picks ----------

async function pickLaneC() {
  phase('Pick')
  const pick = await call(
    cPickPrompt(REPORTS),
    { label: 'pick-c', phase: 'Pick', agentType: 'verifier', model: 'sonnet', effort: 'low', schema: C_PICK },
  )
  if (!pick || !pick.ran) {
    out.outcome = 'pick_failed'
    out.problems.push(`ratings-eval didn't run: ${pick ? short(pick.problems, 200) : 'agent died'}`)
    return null
  }
  if (typeof REPORTS.ratings_eval_examples !== 'string') pick.used_examples = false
  if (pick.problems) out.problems.push(`pick: ${short(pick.problems, 200)}`)
  if (pick.rated < MIN_RATINGS) {
    out.outcome = 'needs_ratings'
    out.tell.push(`lane C self-pick needs ${MIN_RATINGS} rated jobs; ratings-eval counts ${pick.rated}, so ${MIN_RATINGS - pick.rated} more ratings on the Rate jobs page (maddox.teky.example.com)`)
    return null
  }
  const stem = (c) => `scoring ${c.kind} ${lc(c.name)}`
  for (const c of pick.candidates.filter((c) => pickedBefore(stem(c)))) log(`picked before: ${stem(c)}`)
  const open = pick.candidates.filter((c) => c.disagreements > 0 && !pickedBefore(stem(c)))
  if (!open.length) {
    out.outcome = 'nothing_fixable'
    out.problems.push('no band or reason with disagreement left that was not picked before')
    return []
  }
  const c = open.sort((a, b) => b.disagreements - a.disagreements)[0]
  const before = num(pick.metric)
  return [{
    key: `[pick] ${stem(c)} (${c.disagreements} disagreements)`,
    app_ids: [],
    traces: [],
    target: { metric: 'ratings-eval', before, picked_at: pick.now_utc },
    text: `Rule: a scoring change ships only if ratings-eval improves overall AND gets worse in no band. Show it: the fix's tests build a small fake rated set (test persona, fictional jobs, never his real ratings or jobs) and run rating_eval (services/ratings.py) on it before and after the change; put both, overall and per band, in the tests summary. After the land, the recheck reruns ratings-eval on maddox.teky.example.com (metric now ${before ?? 'n/a'}).
Lane C self-pick: the ${c.kind} "${c.name}" has the most disagreement between his ratings and the fit scores (${c.disagreements}).
ratings-eval on maddox (${pick.rated} rated${pick.used_examples ? '' : '; --examples not on maddox yet, so no example jobs'}):
${pick.table}
${pick.metric}
Example jobs:
${c.examples.join('\n') || '(none)'}
Read the examples' score reasons against his reasons to find what the scorer gets wrong (services/scoring.py, the triage prompts, preferences.py scoring fields). Lane C owns the scorer; S owns which jobs come in.
${SC_GUARDS}`,
  }]
}

async function pickLaneS() {
  phase('Pick')
  const pick = await call(
    sPickPrompt(REPORTS),
    { label: 'pick-s', phase: 'Pick', agentType: 'verifier', model: 'sonnet', effort: 'low', schema: S_PICK },
  )
  if (!pick || !pick.ran) {
    out.outcome = 'pick_failed'
    out.problems.push(`sources report didn't run: ${pick ? short(pick.problems, 200) : 'agent died'}`)
    return null
  }
  if (pick.problems) out.problems.push(`pick: ${short(pick.problems, 200)}`)
  const stem = (c) => `sources ${lc(c.source)}/${c.pool}`
  for (const c of pick.candidates.filter((c) => pickedBefore(stem(c)))) log(`picked before: ${stem(c)}`)
  const open = pick.candidates.filter((c) => c.lost > 0 && !pickedBefore(stem(c)))
  if (!open.length) {
    out.outcome = 'nothing_fixable'
    out.problems.push('no source and pool losing jobs left that was not picked before')
    return []
  }
  const c = open.sort((a, b) => b.lost - a.lost)[0]
  const where = poolHost(c.pool) === 'harness' ? 'the practice harness' : 'maddox.teky.example.com'
  return [{
    key: `[pick] ${stem(c)}: ${c.cause} (${c.lost} lost a week)`,
    app_ids: [],
    traces: [],
    target: { metric: 'sources-report', before: c.before, source: lc(c.source), pool: c.pool, picked_at: pick.now_utc },
    text: `Lane S self-pick: ${c.source} (${c.pool} pool) loses the most jobs on the way to a good fit on a fillable ATS: ${c.lost} in the last 7 days, mostly ${c.cause}. ${c.why}
Its rows:
${c.rows}
Report (this pool's numbers are from ${where}):
${pick.report}
${poolHost(c.pool) === 'harness' ? 'Sample the lost jobs (read-only queries on the practice harness)' : 'Work from the rows above (agents can\'t reach maddox.teky.example.com: never ssh there)'} to find the biggest cause, and fix that. The metric is fillable_ats per 7 days for ${c.source} in the ${c.pool} pool (now ${c.before}); the recheck reads it a week after the land. Never blocked hosts (teky.http.is_blocked_host); never an aggregator's redirect link.
${SC_GUARDS}`,
  }]
}

// ---------- S/C recheck: the numbers the due targets name ----------
// lane-next passes only the targets due now; one it gets back on this line's `targets` is done.
// A target this tick can't read (not deployed, too early, the read failed) stays off the line, so
// a later tick offers it again.
async function recheckTargets(targets) {
  const notes = []
  const read = []
  const held = []
  const hold = (why, outcome) => { held.push(outcome); out.problems.push(why) }
  for (const t of targets) {
    if (t.metric === 'ratings-eval') {
      const sha = String(t.sha || '')
      if (!/^[0-9a-f]{7,40}$/.test(sha)) {
        hold(`ratings-eval target without a sha: ${JSON.stringify(t)}`, 'bad_args')
        continue
      }
      const dep = shaGet(REPORTS.deployed, sha)
      if (dep !== true) {
        hold(`${sha} not deployed on maddox yet (the main session's check at ${REPORTS.ran_at_utc || 'an unknown time'}${dep === false ? '' : ': no clear answer'})`, 'not_deployed')
        continue
      }
      const r = await call(
        cRecheckPrompt(REPORTS, sha),
        { label: `recheck-ratings:${sha}`, phase: 'Recheck', agentType: 'verifier', model: 'sonnet', effort: 'low', schema: RATINGS_RECHECK },
      )
      if (!r) {
        hold(`ratings recheck agent died (${sha})`, 'recheck_failed')
      } else if (!r.deployed) {
        hold(`${sha} (${r.landed_sha || 'not found on origin/main'}) not deployed on maddox yet${r.problems ? `: ${short(r.problems, 160)}` : ''}`, 'not_deployed')
      } else if (!r.ran) {
        hold(`ratings-eval didn't run (${sha}): ${short(r.problems, 200)}`, 'recheck_failed')
      } else {
        const after = num(r.metric)
        notes.push(`ratings-eval ${t.before ?? 'n/a'} -> ${after ?? 'n/a'} (${r.landed_sha}; bands ${short(r.table, 200)})`)
        read.push({ ...t, after })
      }
    } else if (t.metric === 'sources-report') {
      if (!t.source || !t.pool) {
        hold(`sources target without source or pool: ${JSON.stringify(t)}`, 'bad_args')
        continue
      }
      // No not_before: lane-next counts it due; read the last 7 days. window_days (his 11-24 ask
      // for speed: 2) is how long after the land the jobs are counted from.
      const since = sinceOf(t)
      const r = await call(
        sRecheckPrompt(REPORTS, t, since),
        { label: `recheck-sources:${t.source}/${t.pool}`, phase: 'Recheck', agentType: 'verifier', model: 'haiku', effort: 'low', schema: SOURCES_RECHECK },
      )
      if (!r || !r.ran) {
        hold(`sources-metric didn't run (${t.source}/${t.pool}): ${r ? short(r.problems, 200) : 'agent died'}`, 'recheck_failed')
      } else if (t.not_before && Date.parse(r.now_utc) < Date.parse(t.not_before)) {
        hold(`sources recheck of ${t.source}/${t.pool} waits until ${t.not_before}`, 'too_early')
      } else {
        const days = r.window_days > 0 ? r.window_days : 7
        const after = Math.round((r.fillable_ats * 7 / days) * 10) / 10
        notes.push(`${t.source}/${t.pool} fillable_ats a week ${t.before ?? 'n/a'} -> ${after} (raw ${r.jobs} jobs, ${r.company_page} company_page, ${r.fillable_ats} fillable_ats in ${days} days since ${since || '7 days ago'})`)
        read.push({ ...t, after })
      }
    } else {
      hold(`unknown recheck metric ${JSON.stringify(t.metric)}`, 'bad_args')
    }
  }
  if (!read.length) {
    // No line: lane-next offers the same targets again.
    out.outcome = held.includes('not_deployed') ? 'not_deployed' : held.includes('too_early') ? 'too_early' : held.includes('recheck_failed') ? 'recheck_failed' : held[0] || 'recheck_nothing_to_run'
    return finish(null)
  }
  // Line metric: one target's numbers; for several, the sums over the targets of the first one's
  // metric (all numeric), so a lane's two changes count as one move.
  const same = read.filter((t) => t.metric === read[0].metric && typeof t.before === 'number' && typeof t.after === 'number')
  let agg = ''
  if (read.length > 1 && same.length) agg = `metric_before/after: sum over ${same.length} ${read[0].metric} target(s)`
  if (read.length - same.length) notes.push(`${read.length - same.length} target(s) not in the line's metric (other metric or no number)`)
  if (held.length) notes.push(`${held.length} target(s) left for a later tick`)
  out.outcome = 'rechecked'
  out.metric = [agg, ...notes].filter(Boolean).join('; ')
  const entry = { action: 'recheck', item: null, land: null, outcome: out.outcome, targets: read, why: short(out.metric, 300) }
  if (same.length) {
    const sum = (k) => Math.round(same.reduce((n, t) => n + t[k], 0) * 1000) / 1000
    Object.assign(entry, { metric_before: sum('before'), metric_after: sum('after') })
  }
  return finish(entry)
}

// ---------- one item: diagnose, fix, tier, review, commit, land ----------
// Returns 'landed' (land started, line written), 'stop' (cycle over, line written), 'tried' (a fix
// ladder ran and failed), or 'skipped' (no fix attempted).
async function work(it) {
  let d = null
  const laneA = LANE === 'access' && ACTION === 'new' && !IN.direct
  const H = PERSONA ? 'harness-quinn' : 'harness'
  const quinnData = PERSONA ? `\nThese traces are Quinn's real applications: copy what you need to var/artifacts/harness-quinn/ (0700) only; fixtures and tests use synthetic data from backend/tests/fixtures/profile.yaml, never Quinn's values.` : ''
  if (ACTION === 'new' || ACTION === 'fix-main') {
    phase('Diagnose')
    diagnoses += 1
    const evidence = laneA
      ? `1. Real page first, mandatory: copy the newest trace of the item's apps from the harness VM unless it is already in ${ROOT}/var/artifacts/${H}/<app-id>/: \`${PERSONA ? 'umask 077 && ' : ''}mkdir -p ${ROOT}/var/artifacts/${H}/<app-id> && ssh teky-harness 'ssh -F ~/.colima/_lima/colima/ssh.config lima-colima "cat <trace path on the VM>"' > ${ROOT}/var/artifacts/${H}/<app-id>/<trace file name>\` (the traces field lists the VM paths). Read the failing field's real DOM in the trace. Quote the element, role, labels and options as seen there in real_dom_evidence; without a real trace, return not_reproducible, never a brief from a mock.
2. Root cause from the real DOM and the adapter code (grep and read ~40-line windows; never read 500+ line files whole). Is the bug ATS-specific or general? If the same question shows up under other wordings, say so, so the fix covers the family.
3. If the stop is an honest one (Teky rightly asks Maddox: a personal fact the profile lacks, a consent or attestation, a policy), return honest_stop.
4. In ${WT}, add a scrubbed fixture the mock ATS serves (backend/tests/apply/mock_ats.py; follow existing captures) and a NOTES.md beside it (page, what fails, root cause), matching the real DOM. Check Workday self-ID/EEO pages for prefilled real answers; leave them out if unsure.`
      : `1. Understand the item: ${ACTION === 'fix-main' ? 'read the failing run\'s log and the commit that broke main.' : 'what it asks, which code it touches (grep, ~40-line windows), and whether it needs real data you can read safely.'}
2. Root cause or plan, with path:line.`
    d = await call(
      `Lane ${LANE} cycle (${ACTION}): diagnose one item and write a fix brief. ${WHERE}

${it.text}
Maddox's earlier answers are in ${ROOT}/.notes/refine/guidance.json ({keys, answer}): if an entry's keys match this item, follow its answer and don't revisit it.
Steps:
${evidence}
${laneA ? 'Set diagnosed_app_id to the application whose trace you read. ' : ''}Last: don't write the fix. Return a brief: expected behaviour, files with path:line, the failing test to write first (named, so it runs alone with -k), and the test command (only the touched tests). already_fixed if origin/main handles it (say how you checked). Set wrote_files honestly.${quinnData}
${CRITICAL}
${SAFETY}`,
      { label: `diagnose:${short(it.key, 50)}`, phase: 'Diagnose', agentType: 'deep', model: 'opus', effort: 'medium', schema: DIAG },
    )
    if (!d) {
      out.problems.push(`diagnose died on ${short(it.key, 80)}`)
      await restore('diagnose died')
      return 'skipped'
    }
    const drop = async (why) => { if (d.wrote_files) await restore(why) }
    if (d.status === 'needs_decision') {
      decide(d.decision || { question: d.root_cause, options: [], recommendation: '' }, 'diagnose hit the critical list')
      await drop('needs a decision')
      return 'skipped'
    }
    if (d.status === 'brief' && laneA && !(d.real_dom_evidence || '').trim()) {
      out.problems.push(`${short(it.key, 80)}: brief without real-DOM evidence, dropped`)
      await drop('no real DOM evidence')
      return 'skipped'
    }
    if (d.status !== 'brief') {
      // A question raised next to an honest stop or a parked item still goes to Maddox.
      if (d.decision && d.decision.question) decide(d.decision, `diagnose (${d.status}) raised a question`)
      if (d.status !== 'already_fixed') out.parked.push({ key: it.key, why: `${d.status}: ${short(d.root_cause, 200)}` })
      else log(`already fixed: ${short(it.key, 80)} (${short(d.root_cause, 120)})`)
      await drop(d.status)
      return 'skipped'
    }
  }

  // Fix ladder
  phase('Fix')
  const fixPrompt = (prev) => `Lane ${LANE} cycle (${ACTION}): fix one item, test-first. ${WHERE}

${it.text}
${d ? `Root cause: ${d.root_cause}\n${d.real_dom_evidence ? `Real DOM evidence (the mock must match it):\n${d.real_dom_evidence}\n` : ''}Brief:\n${d.brief}\nFiles: ${(d.files || []).join(', ')}\nFixtures: ${(d.fixture_paths || []).join(', ')}\nTest command: ${d.test_command || '(only the touched tests)'}` : ''}
${prev ? `\nA previous attempt failed; its report:\n${prev}\nThe worktree still has its changes: keep what is right, fix what isn't.\n` : ''}
Rules:
- Write the failing test first and see it fail (alone, -k), then fix.
${TESTS}
- Check your diff for ATS-specific behaviour leaking into every site.
- Comments sparse, only a non-obvious why. A change is a fix, a feature, a refactor or tests-only, never mixed.
- Don't commit. Return commit_subject: one plain-English subject line in the repo's style (\`git log --oneline -10\`).
- If the fix would hit the critical list, return failed with "needs_decision:" at the start of summary.${quinnData}
${CRITICAL}
${SAFETY}`
  const LADDER = [
    { label: 'fix:sonnet-high', agentType: 'implementer', model: 'sonnet', effort: 'high' },
    { label: 'fix:opus-medium', agentType: 'implementer', model: 'opus', effort: 'medium' },
    { label: 'fix:deep', agentType: 'deep', model: 'opus', effort: 'medium' },
  ]
  let fix = null
  let prev = ''
  for (const rung of LADDER) {
    const r = await call(fixPrompt(prev), { ...rung, phase: 'Fix', schema: FIX })
    if (r && r.status === 'done') {
      fix = r
      break
    }
    if (r && r.summary.startsWith('needs_decision')) {
      decide({ question: r.summary, options: [], recommendation: '' }, 'fix hit the critical list')
      await restore('fix needs a decision')
      return 'tried'
    }
    prev = r ? `${r.summary}\nTests: ${r.tests}` : `${rung.label} ran out of turns without a report; its changes are still in the worktree`
  }
  if (!fix) {
    const patch = await restore('the fix ladder failed')
    out.parked.push({ key: it.key, why: `fix ladder failed: ${short(prev, 160)}${patch ? ` (patch ${patch})` : ''}` })
    out.outcome = 'fix_failed'
    return 'tried'
  }

  // Tier: the script decides, from the staged diff; agents can't lower it.
  phase('Review')
  const tierDiff = `${PATCHES}/${TAG}-tier.diff`
  const tier = await call(
    `In ${WT}: \`git add -A\`, then \`mkdir -p ${PATCHES} && git diff --cached ${PREPARED} > ${tierDiff}\`, then run \`${ROOT}/scripts/review-tier.py --diff ${tierDiff}\` and return its JSON's tier and reasons verbatim, with diff_path ${tierDiff}. Change nothing else.`,
    { label: 'tier', phase: 'Review', agentType: 'implementer', model: 'haiku', effort: 'low', schema: TIER },
  )
  // Only a clean "none" skips review: the tier agent's report can't lower it.
  out.tier = tier && tier.tier === 'none' && !tier.reasons.length ? 'none' : 'review'
  if (!tier) out.problems.push('tier agent died: reviewed anyway')
  log(`tier ${out.tier}: ${tier ? tier.reasons.slice(0, 3).join('; ') : '-'}`)

  if (out.tier === 'review') {
    const intent = `Intent: ${short(it.text, 600)}${d ? ` Root cause: ${d.root_cause}.` : ''} Implementer's summary: ${fix.summary}. Tests: ${fix.tests}. Tier reasons: ${tier ? tier.reasons.join('; ') : 'tier unknown'}.`
    const TOS = `ToS checklist (a "yes" goes in tos_flags): does the diff fetch or automate a new site, change pacing, account creation, CAPTCHA, login or submit handling, add LLM calls, put real profile data in tests, or hit anything else on the critical list? A diff that weakens an existing safeguard (CAPTCHA/blocker detection, pacing, the dry-run gate, blocked hosts) is a bug: blocking, with the fix that restores it.
${CRITICAL}${A.approved ? `\nMaddox has already approved this (his words, recorded): ${A.approved}\nDon't put what that approval covers in tos_flags; flag only critical-list issues outside it.` : ''}
A bug that makes the change answer, tick or claim more than intended (or than his approval covers) is a blocking finding with its fix, never a tos_flag: tos_flags are only for choices Maddox must make (a new site, pacing, accounts, LLM calls, scope he never approved). Don't list one problem in both.`
    const r1 = await call(
      `Review the change in ${WT}: \`git diff --cached ${PREPARED}\` (it is all staged, plus any commits since ${PREPARED}; read them all). ${intent}
Look for correctness bugs, missed edge cases, ATS-specific behaviour leaking into other sites, weak or missing tests, and fixtures with anything that looks like real personal data (the persona is backend/tests/fixtures/profile.yaml). Only real problems are blocking. Report path:line. Run a single test only to settle a finding.
${TOS}`,
      { label: 'review', phase: 'Review', agentType: 'reviewer', model: 'opus', schema: REVIEW },
    )
    if (!r1) {
      await restore('reviewer died')
      out.problems.push('reviewer died; change reverted')
      return 'tried'
    }
    // Notes are reported after the fix round: the re-review says which first-round ones are still open.
    let notes = r1.nonblocking
    if (r1.tos_flags.length) {
      decide({ question: `The fix for ${short(it.key, 80)} touches the critical list: ${r1.tos_flags.join('; ')}`, options: ['Allow it', 'Find another fix', 'Park it'], recommendation: 'Find another fix unless the flag is a false alarm.' }, 'review ToS flag')
      await restore('review flagged the critical list')
      return 'tried'
    }
    if (r1.blocking.length) {
      const applied = await call(
        `In ${WT} the reviewed change is staged; leave it staged, so the fix diff is \`git diff\`. Apply these review findings:
${r1.blocking.map((b) => `- ${b}`).join('\n')}
${r1.nonblocking.length ? `Optional, only if cheap and clearly right:\n${r1.nonblocking.map((b) => `- ${b}`).join('\n')}` : ''}
Test-first where a finding is a bug. Don't commit, don't unstage, don't touch scripts/review-tier.py. ${TESTS}
Return commit_subject for the whole change (staged plus your fix), not just your fix: the current one is ${shq(fix.commit_subject || '(none)')}; keep it unless your fix changes what Teky now does.
${SAFETY}`,
        { label: 'apply-review', phase: 'Review', agentType: 'implementer', model: 'opus', effort: 'medium', schema: FIX },
      )
      if (applied && applied.status === 'done' && applied.commit_subject) fix.commit_subject = applied.commit_subject
      const r2 = applied && applied.status === 'done'
        ? await call(
            `Re-review only the fix diff in ${WT}: run \`git add -N .\` (so new files show), then \`git diff\` (unstaged) is the fix on top of the staged, already-reviewed change. ${intent}
Original blocking findings:
${r1.blocking.map((b) => `- ${b}`).join('\n')}
Check each is resolved and the fix diff adds no new problem. Blocking only for real problems.
${r1.nonblocking.length ? `First-round non-blocking notes:\n${r1.nonblocking.map((b) => `- ${b}`).join('\n')}\nIn nonblocking, list only those the change as it now stands (staged plus the fix diff) still leaves open, plus any new ones.` : 'In nonblocking, list only new notes.'}
${TOS}`,
            { label: 're-review', phase: 'Review', agentType: 'reviewer', model: 'opus', effort: 'medium', schema: REVIEW },
          )
        : null
      if (!r2 || r2.blocking.length || r2.tos_flags.length) {
        const left = r2 ? [...r2.blocking, ...r2.tos_flags] : ['review findings not applied']
        const patch = await restore('blocking findings left after the re-review')
        decide({ question: `Fix for ${short(it.key, 80)} still has blocking findings after the re-review: ${left.join('; ')}${patch ? ` (patch ${patch})` : ''}`, options: ['A next session takes a third round with these findings in the brief', 'Park it'], recommendation: 'A third round only with his OK (CLAUDE.md); else park.' }, 'blocked after re-review')
        out.parked.push({ key: it.key, why: 'blocked after re-review' })
        out.outcome = 'review_blocked'
        return 'tried'
      }
      notes = r2.nonblocking
    }
    if (notes.length) out.problems.push(`review, non-blocking (follow-ups): ${notes.map((x) => short(x, 160)).join(' | ')}`)
  }

  // Commit
  phase('Land')
  const cm = await call(
    `Commit the change in ${WT}.
0. If \`git log --oneline ${PREPARED}..HEAD\` lists commits (a fixer committed against the rules), \`git reset --soft ${PREPARED}\` first so the reviewed change becomes one commit here.
1. \`git add -A\`, then \`git status --short\`: only code, tests and fixtures; never CLAUDE.md, .notes/, .claude/. Run \`scripts/check-forbidden-files.sh\`; if it fails, don't commit: ok=false with its output.
1b. Read \`git diff --cached ${PREPARED}\` itself, not just its --stat. The subject must describe that diff (the change made for: ${shq(short(it.text, 300))}), and must not repeat or paraphrase any subject in \`git log -15 --format=%s origin/main\`: those are earlier, different changes. If the given subject below doesn't match the diff, write your own.
2. \`git -c user.name=maddoxrjohnson -c user.email=276825191+maddoxrjohnson@users.noreply.github.com commit -m "<subject>"\` where the subject is ${fix.commit_subject ? `${shq(fix.commit_subject)} if it reads as plain English, else your own` : 'one you write'}: imperative, under 72 characters, saying what Teky now does differently in plain words (like "Treat 'no longer posted' on a careers page as a closed posting"). Never a cluster key, queue text, pipes, ids, dates, or words like "his answer", "fix-first round", "lane" or "cycle". Optional short plain body, with no trailers or session links. The pre-commit hook may trim whitespace in new fixtures and fail the first commit: then \`git add -A\` and commit again. Don't push.
3. Only after the commit's output is back, in a later turn, run \`git status --short\`, \`git log --oneline ${PREPARED}..HEAD\` and \`date -u +%Y-%m-%dT%H:%M:%SZ\`. Return the short sha, now_utc (the date output) and ok=true if the status is empty and the log is exactly that one commit. Never return before you have seen those outputs.`,
    { label: 'commit', phase: 'Land', agentType: 'implementer', model: 'sonnet', effort: 'low', schema: COMMIT },
  )
  // An agent can answer before its commit's output is back ("pending", "placeholder"): look at the worktree itself.
  if (cm && !cm.ok && !/^[0-9a-f]{7,40}$/.test(String(cm.sha || ''))) {
    const seen = await call(
      `In ${WT}, run \`git status --short\` and \`git log --format=%h ${PREPARED}..HEAD\`, wait for both outputs, then report: ok=true and sha = that one short sha if the status is empty and the log has exactly one line; else ok=false with both outputs as detail. Change nothing.`,
      { label: 'commit-check', phase: 'Land', agentType: 'implementer', model: 'haiku', effort: 'low', schema: COMMIT },
    )
    if (seen && seen.ok && /^[0-9a-f]{7,40}$/.test(String(seen.sha || ''))) Object.assign(cm, seen)
  }
  if (!cm || !cm.ok) {
    out.problems.push(`commit failed: ${cm ? cm.detail : 'agent died'}`)
    await restore('commit failed')
    return 'tried'
  }
  log(`committed ${cm.sha}`)
  const entry = { action: ACTION, item: it.key, sha: cm.sha, tier: out.tier }
  if (laneA && it.app_ids.length) {
    const ids = recheckIds(it, d)
    if (ids.length) entry.recheck_ids = ids
  }
  if (it.target) {
    const now = cm.now_utc || it.target.picked_at
    const t = { ...it.target, sha: cm.sha }
    delete t.picked_at
    if (t.metric === 'sources-report') {
      t.window_days = S_WINDOW_DAYS
      t.not_before = isoPlus(now, S_WINDOW_DAYS) || isoPlus(`${DATE}T23:59:59Z`, S_WINDOW_DAYS)
    }
    entry.targets = [t]
  }
  if (ACTION === 'fix-main') entry.main_run_id = IN.run_id
  const fixWhy = ACTION === 'fix-main' ? `main red on ${short((IN.failing_tests || []).join(', '), 120) || 'its last run'}: ${fix.commit_subject || cm.sha}` : null
  return land(entry, ACTION === 'fix-main' ? [] : IN.land_args || [], fixWhy, it.queue || null)
}

// The main session (lanes skill, step 4) runs land_cmd and then after_land: an agent in between
// misreported exits and skipped the tick or the land itself (11-27/28). lane-ledger.py land writes
// the cycle's line (land_pid; main_run_id for fix-main) itself, so a land waiting on the push lock is
// never invisible to lane-next.
async function land(entry, landArgs, fixWhy, tickItem) {
  phase('Land')
  let fix = fixWhy
  if (!fix && landArgs[0] === '--fix' && landArgs[1]) fix = landArgs[1]
  const s = spent()
  const line = withPersona({ ...entry, ...(PICKED ? { pick: true } : {}), tokens: s.tokens, agents: s.agents })
  out.land_cmd = `${LEDGER} land ${LANE} ${WT} ${LAND_LOG} ${barg(JSON.stringify(line))}${fix ? ` --fix ${barg(fix)}` : ''}`
  out.after_land = []
  if (tickItem) out.after_land.push(`${LEDGER} tick ${LANE} ${barg(tickItem)}`)
  // New work with no apps or numbers to read: lane-next would offer an empty recheck once it lands.
  const nothingToRead = ACTION === 'new' && !['scoring', 'sources', 'deps'].includes(LANE) && !(entry.recheck_ids || []).length && !(entry.targets || []).length
  if (nothingToRead) {
    const rl = withPersona({ action: 'recheck', item: null, land: null, outcome: 'recheck_nothing_to_run', why: `no recheck ids on ${entry.sha || 'this land'}`, tokens: 0, agents: 0 })
    out.after_land.push(`${LEDGER} append ${LANE} ${barg(JSON.stringify(rl))}`)
  }
  // lane-ledger exit 2 writes nothing: the skill appends this line with the stderr as why.
  out.refused_line = { ...line, land: null, outcome: 'land_refused' }
  out.sha = entry.sha || null
  out.land_log = LAND_LOG
  out.recheck_ids = entry.recheck_ids || []
  out.outcome = 'land_ready'
  return 'landed'
}
