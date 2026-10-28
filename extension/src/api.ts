import type {
  CopilotAnswers,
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

export const DEFAULT_BASE_URL = "http://localhost:8000";

export interface Settings {
  baseUrl: string;
  token: string;
}

const LOOPBACK = new Set(["localhost", "127.0.0.1", "[::1]"]);

// The extension only ever talks to the Teky API on this machine, never to a job site.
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
  if (!LOOPBACK.has(url.hostname)) {
    throw new Error("The Teky API has to run on this machine (localhost or 127.0.0.1).");
  }
  return url.origin;
}

export async function loadSettings(): Promise<Settings> {
  const stored = await chrome.storage.local.get(["baseUrl", "token"]);
  return {
    baseUrl: typeof stored.baseUrl === "string" ? stored.baseUrl : DEFAULT_BASE_URL,
    token: typeof stored.token === "string" ? stored.token : "",
  };
}

export async function saveSettings(settings: Settings): Promise<Settings> {
  const saved = { baseUrl: normalizeBaseUrl(settings.baseUrl), token: settings.token.trim() };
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

  constructor(
    baseUrl: string,
    private readonly token: string,
  ) {
    this.baseUrl = normalizeBaseUrl(baseUrl);
  }

  private async request(path: string, init: RequestInit = {}): Promise<Response> {
    const url = new URL(path, this.baseUrl);
    if (url.origin !== this.baseUrl) throw new Error(`Refusing to call ${url.origin}.`);
    const headers = new Headers(init.headers);
    headers.set("Authorization", `Bearer ${this.token}`);
    if (init.body) headers.set("Content-Type", "application/json");
    let response: Response;
    try {
      response = await fetch(url, { ...init, headers, credentials: "omit" });
    } catch {
      throw new ApiError(0, `Can't reach Teky at ${this.baseUrl}. Is it running?`);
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
    return this.json<{ ok: boolean; pairing_id: string }>("/api/copilot/me");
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
