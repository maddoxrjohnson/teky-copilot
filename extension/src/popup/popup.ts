import {
  Api,
  ApiError,
  loadSettings,
  normalizeBaseUrl,
  parseConnectionCode,
  saveSettings,
} from "../api";
import {
  NOTE_LIMIT,
  type AnswerSheet,
  type CopilotMe,
  type FormField,
  type JobSent,
  type Match,
  type NoteResult,
  type OutreachDraft,
  type PageContext,
  type QueuedApplication,
  type Resume,
  type SentListing,
} from "../types";
import { isLinkedIn } from "../page/listing";
import { isNewer, runningVersion } from "../version";
import type { NoteTarget } from "../page/note";
import "./popup.css";

const $ = <T extends HTMLElement>(id: string) => document.getElementById(id) as T;

const status = $<HTMLSpanElement>("status");
const settings = $<HTMLDetailsElement>("settings");
const codeInput = $<HTMLInputElement>("code");
const connectButton = $<HTMLButtonElement>("connect");
const gmailNotice = $<HTMLDivElement>("gmail");
const gmailText = $<HTMLParagraphElement>("gmail-text");
const gmailLink = $<HTMLAnchorElement>("gmail-connect");
const updateNotice = $<HTMLDivElement>("update");
const updateText = $<HTMLParagraphElement>("update-text");
const updateLink = $<HTMLAnchorElement>("update-download");
const updatePlain = $<HTMLSpanElement>("update-download-plain");
const baseUrlInput = $<HTMLInputElement>("base-url");
const reviewLink = $<HTMLAnchorElement>("review-link");
const tokenInput = $<HTMLInputElement>("token");
const saveButton = $<HTMLButtonElement>("save");
const matchLine = $<HTMLParagraphElement>("match");
const queueSelect = $<HTMLSelectElement>("queue");
const sendJobButton = $<HTMLButtonElement>("send-job");
const fillButton = $<HTMLButtonElement>("fill");
const submittedButton = $<HTMLButtonElement>("submitted");
const draftSelect = $<HTMLSelectElement>("drafts");
const draftBody = $<HTMLParagraphElement>("draft-body");
const draftCount = $<HTMLParagraphElement>("draft-count");
const insertButton = $<HTMLButtonElement>("insert");
const sentButton = $<HTMLButtonElement>("sent");
const message = $<HTMLParagraphElement>("message");

let api: Api | null = null;
let tab: chrome.tabs.Tab | null = null;
let queue: QueuedApplication[] = [];
let drafts: OutreachDraft[] = [];
let match: Match | null = null;
let gmail: CopilotMe["gmail"] | null = null;
let release: Pick<CopilotMe, "latest_version" | "download_url"> | null = null;
// Chosen by refresh() when the page is a sure match; render() selects it once the options exist.
let preselect: string | null = null;
// One action at a time: two fills at once would write two applications into one form.
let running = false;

const say = (text: string, error = false) => {
  message.textContent = text;
  message.className = error ? "error" : "";
};

const describe = (app: QueuedApplication) => `${app.job.title} — ${app.job.company}`;

const percent = (m: Match) => `${Math.round(m.confidence * 100)}%`;

const onPage = () => !!tab?.id && /^https?:/.test(tab.url ?? "");

// Only a job id in the URL is sure enough to preselect; a title and company can be a repost.
const sure = (m: { confidence: number } | null) => m?.confidence === 1;

const profilePath = (url: string | null | undefined) => {
  try {
    const parsed = new URL(url ?? "");
    const slug = /^\/in\/([^/]+)/.exec(parsed.pathname)?.[1];
    return isLinkedIn(parsed.href) && slug ? slug.toLowerCase() : null;
  } catch {
    return null;
  }
};

// Every call into the page goes through here, and only from a button the user just clicked.
async function inPage<A extends unknown[], R>(
  func: (...args: A) => R,
  ...args: A
): Promise<Awaited<R>> {
  const tabId = tab?.id;
  if (!tabId || !onPage()) throw new Error("Open the application page in this tab first.");
  await chrome.scripting.executeScript({ target: { tabId }, files: ["inject.js"] });
  const [result] = await chrome.scripting.executeScript({ target: { tabId }, func, args });
  return result?.result as Awaited<R>;
}

async function busy(button: HTMLButtonElement, work: () => Promise<void>) {
  if (running) return;
  running = true;
  button.disabled = true;
  render();
  say("");
  try {
    await work();
  } catch (error) {
    say(error instanceof Error ? error.message : String(error), true);
  } finally {
    running = false;
    render();
  }
}

function render() {
  const connected = !!api;
  status.textContent = connected ? "Connected" : "Not connected";
  status.className = connected ? "status on" : "status";

  const chosen = preselect ?? queueSelect.value;
  preselect = null;
  queueSelect.replaceChildren(
    new Option(queue.length ? "Pick an application…" : "Nothing approved is waiting", ""),
    ...queue.map((app) => {
      const label =
        match?.application_id === app.application_id
          ? `${describe(app)} (match ${percent(match)})`
          : describe(app);
      return new Option(label, app.application_id);
    }),
  );
  queueSelect.value = queue.some((a) => a.application_id === chosen) ? chosen : "";
  const matched = queue.find((a) => a.application_id === match?.application_id);
  matchLine.textContent = !connected
    ? "Pair with Teky in Settings to begin."
    : matched && match
      ? sure(match)
        ? `This page is ${describe(matched)}. Pick another below if it isn't.`
        : `This page might be ${describe(matched)} (${percent(match)} sure). Teky will ask before filling.`
      : "No queued application matches this page. Pick one below.";
  queueSelect.disabled = running;
  sendJobButton.disabled = running || !connected || !onPage();
  fillButton.disabled = running || !connected || !onPage();
  submittedButton.disabled = running || !connected || !queueSelect.value;

  const draftChosen = draftSelect.value;
  draftSelect.replaceChildren(
    new Option(drafts.length ? "Pick a draft…" : "No approved LinkedIn drafts", ""),
    ...drafts.map((d) => {
      const where = [d.contact.title, d.contact.company].filter(Boolean).join(", ");
      return new Option(where ? `${d.contact.name} (${where})` : d.contact.name, d.draft_id);
    }),
  );
  draftSelect.value = drafts.some((d) => d.draft_id === draftChosen) ? draftChosen : "";
  const draft = drafts.find((d) => d.draft_id === draftSelect.value);
  draftBody.textContent = draft?.body ?? "";
  draftCount.textContent = draft
    ? `${draft.body.length}/${NOTE_LIMIT} characters (200 on a free account)${draft.note_fits ? "" : " — too long for a connection note; fine for a message"}`
    : "";
  draftCount.className = draft && !draft.note_fits ? "error" : "muted";
  draftSelect.disabled = running;
  saveButton.disabled = running;
  connectButton.disabled = running;
  renderGmail();
  renderUpdate();
  insertButton.disabled = running || !connected || !draft || !onPage();
  sentButton.disabled = running || !connected || !draft;
}

// Same wording as the dashboard's Gmail banner.
function renderGmail() {
  const url = api && gmail?.connect_url ? gmail.connect_url : null;
  const text = !url
    ? ""
    : !gmail?.connected
      ? "Gmail isn't connected — until you connect it, Teky can't read confirmations and security codes."
      : gmail.expired
        ? "Gmail access lapsed — until you reconnect, Teky can't read confirmations and security codes."
        : gmail.expires_soon
          ? "Gmail access ends soon — reconnect to keep it working."
          : "";
  gmailNotice.hidden = !text;
  gmailText.textContent = text;
  gmailLink.textContent = gmail?.connected ? "Reconnect Gmail" : "Connect Gmail";
  // Only ever links to a page on the Teky the extension is paired with.
  const ours = !!url && !!api && sameOrigin(url, api.baseUrl);
  gmailLink.hidden = !ours;
  if (ours && url) gmailLink.href = url;
  else gmailLink.removeAttribute("href");
}

function renderUpdate() {
  const running = runningVersion();
  const latest = api ? release?.latest_version : null;
  const behind = !!latest && !!running && isNewer(latest, running);
  updateNotice.hidden = !behind;
  updateText.textContent = behind
    ? `A new version of Teky Copilot is available (${latest}; you have ${running}).`
    : "";
  // The zip comes from Teky's dashboard, on the same host as the API it's paired with.
  const url = behind ? release?.download_url : null;
  const ours = !!url && !!api && sameHost(url, api.baseUrl);
  updateLink.hidden = !ours;
  updatePlain.hidden = ours;
  if (ours && url) updateLink.href = url;
  else updateLink.removeAttribute("href");
}

function sameHost(url: string, origin: string) {
  try {
    const parsed = new URL(url);
    return (
      ["http:", "https:"].includes(parsed.protocol) && parsed.hostname === new URL(origin).hostname
    );
  } catch {
    return false;
  }
}

function sameOrigin(url: string, origin: string) {
  try {
    return new URL(url).origin === origin;
  } catch {
    return false;
  }
}

async function refresh() {
  if (!api) return;
  const page: PageContext = { url: tab?.url ?? "", title: tab?.title ?? null, company: null };
  const [queued, linkedin, found] = await Promise.all([
    api.queue(),
    api.linkedinDrafts(),
    onPage() ? api.match(page) : Promise.resolve(null),
  ]);
  queue = queued;
  drafts = linkedin;
  match = found;
  if (sure(match) && match) preselect = match.application_id;
  render();
}

async function connect() {
  const saved = await loadSettings();
  baseUrlInput.value = saved.baseUrl;
  tokenInput.value = saved.token;
  api = null;
  gmail = null;
  release = null;
  if (!saved.token) {
    settings.open = true;
    return;
  }
  const candidate = new Api(saved.baseUrl, saved.token, saved.accessId, saved.accessSecret);
  const me = await candidate.me();
  gmail = me.gmail ?? null;
  release = { latest_version: me.latest_version ?? null, download_url: me.download_url ?? "" };
  api = candidate;
  await refresh();
}

async function fillForm() {
  if (!api) return;
  let applicationId = queueSelect.value;
  if (!applicationId) {
    const page = await inPage(() => window.tekyCopilot?.pageContext());
    match = page ? await api.match(page) : null;
    if (!match) throw new Error("Couldn't tell which application this is. Pick it from the list.");
    const guess = queue.find((a) => a.application_id === match?.application_id);
    if (
      !sure(match) &&
      !confirm(`Fill this form as ${guess ? describe(guess) : "the matched application"}?`)
    ) {
      return;
    }
    applicationId = match.application_id;
    queueSelect.value = applicationId;
  }
  const app = queue.find((a) => a.application_id === applicationId);
  say("Reading the form…");
  const fields = await inPage(() => window.tekyCopilot?.extract());
  if (!fields) throw new Error("Open the application form first, then click Fill again.");
  if (!fields.length) throw new Error("The open form has no fields Teky can fill.");
  reviewLink.hidden = true;
  say("Teky is working out the answers. This can take half a minute.");
  const sheet = await api.answers(applicationId, fields, tab?.url ?? null);
  if (sheet.needs_review) {
    // Nothing is filled until the user has seen every answer; the drafts are saved even if
    // this popup closes while Teky writes them.
    say(
      "Teky saved its answers to the application's Form tab. Approve them there, then come back and click Fill again.",
    );
    if (sheet.review_url) {
      reviewLink.href = sheet.review_url;
      reviewLink.hidden = false;
    }
    return;
  }
  const wantsResume = sheet.answers.some(
    (a) => typeof a.value === "object" && !Array.isArray(a.value) && a.value.kind === "resume",
  );
  const resume = wantsResume
    ? await api.resumePdf(applicationId, app?.resume_pdf_url ?? null)
    : null;
  say("Filling…");
  const summary = await inPage(
    (f: FormField[], s: AnswerSheet, r: Resume | null) => window.tekyCopilot?.fill(f, s, r),
    fields,
    sheet,
    resume,
  );
  if (!summary) throw new Error("Teky couldn't fill this page.");
  await api.filled(applicationId, summary);
  say(
    `Filled ${summary.filled}, ${summary.flagged} to check. Review the form, submit it yourself, then come back and press "I submitted it".`,
  );
}

// The API's minimum; anything shorter is a teaser line, not the posting.
const DESCRIPTION_MIN = 200;
// How long a sent job stays the one an apply page opened from its tab is tied to.
const REMEMBER_MS = 6 * 60 * 60 * 1000;

const describeJob = (job: { title: string; company: string }) => `${job.title} — ${job.company}`;

interface SentFromTab {
  job_id: string;
  at: number;
}

const tabKey = (id: number) => `sent:${id}`;

// LinkedIn opens a company's Apply page in a new tab, whose opener is the listing's tab.
async function sentFromTab(): Promise<string | null> {
  const ids = [tab?.openerTabId, tab?.id].filter((id): id is number => id !== undefined);
  const stored = await chrome.storage.session.get(ids.map(tabKey));
  for (const id of ids) {
    const sent = stored[tabKey(id)] as SentFromTab | undefined;
    if (sent && Date.now() - sent.at < REMEMBER_MS) return sent.job_id;
  }
  return null;
}

function sentMessage(sent: JobSent): string {
  const job = describeJob(sent);
  if (sent.application_id) {
    return `Teky already has an application for ${job} (${(sent.application_status ?? "").replace(/_/g, " ")}).`;
  }
  if (sent.outcome === "linked") {
    if (sent.ats_linked)
      return `${job} is already on its company's ATS; Teky fills that form itself.`;
    const missing = sent.has_description ? "" : " It still needs the description from the listing.";
    return `Tied this page to ${job}. Teky looks for its form here to fill in itself.${missing}`;
  }
  const start = sent.created ? `Added ${job} to Teky.` : `Sent ${job} to Teky.`;
  const scored = " It scores and tailors it now, and applies even if it scores under your bar.";
  return start + scored;
}

async function sendJob() {
  if (!api) return;
  const listing = await inPage(() => window.tekyCopilot?.describeListing());
  if (!listing) throw new Error("Teky couldn't read this page.");
  const { page, location, description, apply } = listing;
  const text = description && description.text.length >= DESCRIPTION_MIN ? description.text : null;
  const body: SentListing = {
    url: page.url,
    title: page.title,
    company: page.company,
    location,
    text,
    apply,
    job_id: await sentFromTab(),
    confirmed: false,
  };
  let sent: JobSent;
  try {
    sent = await api.sendListing(body);
    if (sent.outcome === "confirm") {
      if (!confirm(`Is this page for ${describeJob(sent)}?`)) return;
      sent = await api.sendListing({ ...body, job_id: sent.job_id, confirmed: true });
    }
  } catch (error) {
    if (error instanceof ApiError && error.code === "description_too_short") {
      throw new Error(
        "Couldn't find the job description on this page. Open the job's own listing.",
      );
    }
    throw error;
  }
  if (sent.outcome === "sent" && tab?.id !== undefined) {
    const remembered: SentFromTab = { job_id: sent.job_id, at: Date.now() };
    await chrome.storage.session.set({ [tabKey(tab.id)]: remembered });
  }
  const easy = apply?.kind === "easy_apply" && !sent.application_id && sent.outcome === "sent";
  const external = apply?.kind === "external" && !sent.application_id && sent.outcome === "sent";
  const next = easy
    ? " You apply with Easy Apply; the copilot fills it in once you approve the application."
    : external && !sent.ats_linked
      ? " If Teky can't find the company's form, click Apply here and send that page too."
      : "";
  say(sentMessage(sent) + next);
}

async function markSubmitted() {
  const app = queue.find((a) => a.application_id === queueSelect.value);
  if (!api || !app) return;
  if (!confirm(`Did you press Submit on ${describe(app)} yourself?`)) return;
  await api.submitted(app.application_id);
  queue = queue.filter((a) => a !== app);
  if (match?.application_id === app.application_id) match = null;
  say(`Recorded ${describe(app)} as submitted.`);
}

async function insertDraft() {
  const draft = drafts.find((d) => d.draft_id === draftSelect.value);
  if (!api || !draft) return;
  const insert = (target: NoteTarget) =>
    inPage(
      (body: string, t: NoteTarget): NoteResult | undefined =>
        window.tekyCopilot?.insertNote(body, t),
      draft.body,
      target,
    );
  const contact = draft.contact.name;
  const onProfile =
    !!profilePath(draft.contact.profile_url) &&
    profilePath(tab?.url) === profilePath(draft.contact.profile_url);
  let result = await insert({ contact, confirmed: false, onProfile });
  if (result && !result.ok && "confirm" in result) {
    const box = result.heading ? `The box Teky found ("${result.heading}")` : "The box Teky found";
    if (!confirm(`${box} doesn't name ${contact}. Is it really for ${contact}?`)) return;
    result = await insert({ contact, confirmed: true, onProfile });
  }
  if (!result) throw new Error("Teky couldn't reach this page.");
  if (!result.ok) throw new Error("error" in result ? result.error : "Nothing was inserted.");
  await api.inserted(draft.draft_id);
  say('Draft inserted. Read it over, send it yourself, then press "I sent it".');
}

async function markSent() {
  const draft = drafts.find((d) => d.draft_id === draftSelect.value);
  if (!api || !draft) return;
  if (!confirm(`Did you press Send to ${draft.contact.name} yourself?`)) return;
  await api.sent(draft.draft_id);
  drafts = drafts.filter((d) => d !== draft);
  say(`Recorded the note to ${draft.contact.name} as sent.`);
}

$<HTMLFormElement>("code-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void busy(connectButton, async () => {
    await saveSettings(parseConnectionCode(codeInput.value));
    codeInput.value = "";
    await connect();
    if (api) settings.open = false;
    say("Connected to Teky.");
  });
});
$<HTMLFormElement>("settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void busy(saveButton, async () => {
    const baseUrl = normalizeBaseUrl(baseUrlInput.value);
    const stored = await loadSettings();
    // Never send one server's token or Access secret to another; a token typed for the new
    // address is kept.
    const same = stored.baseUrl === baseUrl;
    const token = tokenInput.value.trim();
    await saveSettings({
      baseUrl,
      token: same || token !== stored.token.trim() ? token : "",
      accessId: same ? stored.accessId : "",
      accessSecret: same ? stored.accessSecret : "",
    });
    await connect();
    if (api) settings.open = false;
    say(api ? "Connected to Teky." : "Saved. Paste a pairing token to connect.");
  });
});
queueSelect.addEventListener("change", render);
draftSelect.addEventListener("change", render);
sendJobButton.addEventListener("click", () => void busy(sendJobButton, sendJob));
fillButton.addEventListener("click", () => void busy(fillButton, fillForm));
submittedButton.addEventListener("click", () => void busy(submittedButton, markSubmitted));
insertButton.addEventListener("click", () => void busy(insertButton, insertDraft));
sentButton.addEventListener("click", () => void busy(sentButton, markSent));

void (async () => {
  [tab = null] = await chrome.tabs.query({ active: true, currentWindow: true });
  try {
    await connect();
  } catch (error) {
    settings.open = true;
    say(error instanceof Error ? error.message : String(error), true);
  }
  render();
})();
