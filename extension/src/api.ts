import type {
  CopilotAnswers,
  CopilotMe,
  DescriptionSaved,
  FillSummary,
  FormField,
  JobMatch,
  JobSent,
  Match,
  OutreachDraft,
  PageContext,
  QueuedApplication,
  Resume,
  SentListing,
} from "./types";
import { isPlatform } from "./page/listing";
import { runningVersion } from "./version";

export const DEFAULT_BASE_URL = "http://localhost:8000";

export interface Settings {
  baseUrl: string;
  token: string;
  // A Cloudflare Access service token, for a Teky behind Access on another machine.
  accessId: string;
  accessSecret: string;
}

const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

// Teky on this machine over http, or on another one over https; never a job site.
export function normalizeBaseUrl(input: string): string {
  let url: URL;
  try {
    url = new URL(input.trim());
  } catch {
    throw new Error("That isn't a URL.");
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("The API URL has to start with http:// or https://.");
  }
  if (url.username || url.password) {
    throw new Error("Leave the user name and password out of the API URL.");
  }
  if (url.protocol === "http:" && !LOOPBACK.has(url.hostname)) {
    throw new Error("Use https:// for a Teky on another machine.");
  }
  if (isPlatform(url.href)) throw new Error("That's a job site, not Teky.");
  return url.origin;
}

const NOT_A_CODE = "That isn't a Teky connection code. Copy it again from Teky.";

// The dashboard's code is base64url JSON: {v: 1, url, token, access_id?, access_secret?}.
export function parseConnectionCode(code: string): Settings {
  let data: unknown;
  try {
    const b64 = code.trim().replace(/-/g, "+").replace(/_/g, "/");
    const binary = atob(b64 + "=".repeat((4 - (b64.length % 4)) % 4));
    const bytes = Uint8Array.from(binary, (c) => c.charCodeAt(0));
    data = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes));
  } catch {
    throw new Error(NOT_A_CODE);
  }
  if (typeof data !== "object" || data === null || Array.isArray(data)) throw new Error(NOT_A_CODE);
  const { v, url, token, access_id, access_secret } = data as Record<string, unknown>;
  if (v !== 1 || typeof url !== "string" || typeof token !== "string" || !token.trim()) {
    throw new Error(NOT_A_CODE);
  }
  const noAccess = access_id === undefined && access_secret === undefined;
  const withAccess =
    typeof access_id === "string" &&
    !!access_id &&
    typeof access_secret === "string" &&
    !!access_secret;
  if (!noAccess && !withAccess) throw new Error(NOT_A_CODE);
  // A bad address keeps its own message: it's a server setting to fix, not a bad copy.
  return {
    baseUrl: normalizeBaseUrl(url),
    token: token.trim(),
    accessId: withAccess ? access_id : "",
    accessSecret: withAccess ? access_secret : "",
  };
}

export async function loadSettings(): Promise<Settings> {
  const stored = await chrome.storage.local.get(["baseUrl", "token", "accessId", "accessSecret"]);
  const text = (value: unknown) => (typeof value === "string" ? value : "");
  return {
    baseUrl: typeof stored.baseUrl === "string" ? stored.baseUrl : DEFAULT_BASE_URL,
    token: text(stored.token),
    accessId: text(stored.accessId),
    accessSecret: text(stored.accessSecret),
  };
}

export async function saveSettings(settings: Settings): Promise<Settings> {
  const saved: Settings = {
    baseUrl: normalizeBaseUrl(settings.baseUrl),
    token: settings.token.trim(),
    accessId: settings.accessId.trim(),
    accessSecret: settings.accessSecret.trim(),
  };
  await chrome.storage.local.set(saved);
  return saved;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly code: string | null = null,
  ) {
    super(message);
  }
}

export class Api {
  readonly baseUrl: string;

  // Set once this Teky turned the version header away, so later writes leave it off too.
  private versionRefused = false;

  constructor(
    baseUrl: string,
    private readonly token: string,
    private readonly accessId = "",
    private readonly accessSecret = "",
  ) {
    this.baseUrl = normalizeBaseUrl(baseUrl);
  }

  private async request(path: string, init: RequestInit = {}): Promise<Response> {
    const url = new URL(path, this.baseUrl);
    if (url.origin !== this.baseUrl) throw new Error(`Refusing to call ${url.origin}.`);
    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${this.token}`);
    const version = this.versionRefused ? null : runningVersion();
    if (version) headers.set("X-Teky-Copilot-Version", version);
    if (this.accessId && this.accessSecret) {
      headers.set("CF-Access-Client-Id", this.accessId);
      headers.set("CF-Access-Client-Secret", this.accessSecret);
    }
    if (init.body) headers.set("Content-Type", "application/json");
    // A redirect is Access's login page or something moving the token elsewhere; never follow it.
    const send = (sent: Headers) =>
      fetch(url, { ...init, headers: sent, credentials: "omit", redirect: "manual" });
    let response: Response;
    try {
      response = await send(headers).catch(async (error: unknown) => {
        // A Teky older than the version header refuses its CORS preflight; ask without it. Only
        // a GET is asked twice, since a write that failed mid-flight may have landed.
        const method = (init.method ?? "GET").toUpperCase();
        if (!version || method !== "GET") throw error;
        const without = new Headers(headers);
        without.delete("X-Teky-Copilot-Version");
        const retried = await send(without);
        this.versionRefused = true;
        return retried;
      });
    } catch {
      throw new ApiError(0, `Can't reach Teky at ${this.baseUrl}. Is it running?`);
    }
    if (response.type === "opaqueredirect" || response.status === 0) {
      throw new ApiError(
        0,
        "Cloudflare Access (or the server) turned the extension away. Paste a new connection code from Teky.",
      );
    }
    if (!response.ok) {
      const { message, code } = await errorBody(response);
      throw new ApiError(response.status, message, code);
    }
    return response;
  }

  private async json<T>(path: string, body?: unknown, method = "POST"): Promise<T> {
    const init: RequestInit = body === undefined ? {} : { method, body: JSON.stringify(body) };
    const response = await this.request(path, init);
    return (await response.json()) as T;
  }

  private async report(path: string, body: unknown = {}): Promise<void> {
    await this.request(path, { method: "POST", body: JSON.stringify(body) });
  }

  me() {
    return this.json<CopilotMe>("/api/copilot/me");
  }

  queue() {
    return this.json<QueuedApplication[]>("/api/copilot/queue");
  }

  async match(page: PageContext): Promise<Match | null> {
    try {
      return await this.json<Match>("/api/copilot/match", page);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  }

  async matchJob(page: PageContext): Promise<JobMatch | null> {
    try {
      return await this.json<JobMatch>("/api/copilot/jobs/match", page);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  }

  sendListing(listing: SentListing) {
    return this.json<JobSent>("/api/copilot/jobs", listing);
  }

  sendDescription(jobId: string, text: string, pageUrl: string) {
    return this.json<DescriptionSaved>(
      `/api/copilot/jobs/${jobId}/description`,
      { text, page_url: pageUrl },
      "PUT",
    );
  }

  answers(applicationId: string, fields: FormField[], pageUrl: string | null) {
    return this.json<CopilotAnswers>(`/api/copilot/applications/${applicationId}/answers`, {
      fields,
      page_url: pageUrl,
    });
  }

  async resumePdf(applicationId: string, url: string | null): Promise<Resume> {
    const response = await this.request(
      url ?? `/api/copilot/applications/${applicationId}/resume.pdf`,
    );
    const name = fileName(response.headers.get("Content-Disposition")) ?? "Resume.pdf";
    return { name, base64: toBase64(await response.arrayBuffer()) };
  }

  filled(applicationId: string, summary: FillSummary) {
    return this.report(`/api/copilot/applications/${applicationId}/filled`, summary);
  }

  submitted(applicationId: string) {
    return this.report(`/api/copilot/applications/${applicationId}/submitted`);
  }

  linkedinDrafts() {
    return this.json<OutreachDraft[]>("/api/copilot/outreach/linkedin");
  }

  inserted(draftId: string) {
    return this.report(`/api/copilot/outreach/${draftId}/inserted`);
  }

  sent(draftId: string) {
    return this.report(`/api/copilot/outreach/${draftId}/sent`);
  }
}

async function errorBody(response: Response): Promise<{ message: string; code: string | null }> {
  if (response.status === 401) {
    return { message: "Teky rejected the pairing token. Pair again.", code: null };
  }
  try {
    const body = (await response.json()) as { detail?: unknown; code?: unknown };
    const code = typeof body.code === "string" ? body.code : null;
    if (typeof body.detail === "string") return { message: body.detail, code };
  } catch {
    // not JSON
  }
  return { message: `Teky answered ${response.status}.`, code: null };
}

// Starlette sends a non-ASCII-safe name (one with spaces, say) as RFC 5987 filename*.
export function fileName(disposition: string | null): string | null {
  const encoded = /filename\*\s*=\s*[\w-]+'[^']*'([^;]+)/i.exec(disposition ?? "")?.[1];
  if (encoded) {
    try {
      return decodeURIComponent(encoded.trim());
    } catch {
      // fall through to the plain form
    }
  }
  return /filename\s*=\s*"?([^";]+)"?/i.exec(disposition ?? "")?.[1]?.trim() ?? null;
}

export function toBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return btoa(binary);
}
