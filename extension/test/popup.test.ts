import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AnswerSheet, FormField, QueuedApplication } from "../src/types";
import { read } from "./load";

const app = (id: string): QueuedApplication => ({
  application_id: id,
  job: { title: `Engineer ${id}`, company: "Acme", location: null, url: null, platform: null },
  resume_pdf_url: null,
  approved_at: null,
});

const api = vi.hoisted(() => ({
  baseUrl: "http://localhost:8000",
  me: vi.fn(),
  queue: vi.fn(),
  linkedinDrafts: vi.fn(),
  match: vi.fn(),
  answers: vi.fn(),
  filled: vi.fn(),
  sendListing: vi.fn(),
  inserted: vi.fn(),
}));

const LOCAL = { baseUrl: "http://localhost:8000", token: "secret", accessId: "", accessSecret: "" };

const stored = vi.hoisted(() => ({
  settings: { baseUrl: "", token: "", accessId: "", accessSecret: "" },
  Api: vi.fn(function () {
    return api;
  }),
}));

vi.mock("../src/api", async (importActual) => {
  const actual = await importActual<typeof import("../src/api")>();
  return {
    Api: stored.Api,
    ApiError: class extends Error {},
    normalizeBaseUrl: actual.normalizeBaseUrl,
    parseConnectionCode: actual.parseConnectionCode,
    loadSettings: async () => ({ ...stored.settings }),
    saveSettings: async (s: typeof stored.settings) => {
      stored.settings = { ...s, baseUrl: actual.normalizeBaseUrl(s.baseUrl) };
      return stored.settings;
    },
  };
});

const field: FormField = {
  key: "#name",
  label: "Name",
  kind: "text",
  required: true,
  options: [],
  option_keys: [],
  current_value: null,
  section: null,
  help_text: null,
};

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));
const button = (id: string) => document.getElementById(id) as HTMLButtonElement;
const link = (id: string) => document.getElementById(id) as HTMLAnchorElement;
const select = (id: string) => document.getElementById(id) as HTMLSelectElement;

const input = (id: string) => document.getElementById(id) as HTMLInputElement;
const gmail = (over: Partial<Record<string, unknown>> = {}) => ({
  gmail: {
    connected: true,
    expired: false,
    expires_soon: false,
    connect_url: "http://localhost:8000/api/gmail/connect",
    ...over,
  },
});

let insertNote: ReturnType<typeof vi.fn>;

async function open(url = "https://boards.example.com/job/1") {
  vi.stubGlobal("chrome", {
    tabs: { query: async () => [{ id: 7, url }] },
    runtime: { getManifest: () => ({ version: "0.2.0" }) },
    storage: { session: { get: async () => ({}), set: async () => undefined } },
    scripting: {
      executeScript: async ({ func, args }: { func?: (...a: unknown[]) => unknown; args?: [] }) =>
        func ? [{ result: func(...(args ?? [])) }] : [],
    },
  });
  await import("../src/popup/popup");
  await settle();
}

beforeEach(() => {
  vi.resetModules();
  stored.settings = { ...LOCAL };
  document.body.innerHTML = /<body>([\s\S]*)<\/body>/.exec(read("../public/popup.html"))?.[1] ?? "";
  api.me.mockResolvedValue({});
  api.queue.mockResolvedValue([app("a1"), app("a2")]);
  api.linkedinDrafts.mockResolvedValue([]);
  api.match.mockResolvedValue(null);
  api.filled.mockResolvedValue(undefined);
  insertNote = vi.fn(() => ({ ok: true, target: "note" }));
  window.tekyCopilot = {
    extract: () => [field],
    fill: () => ({ filled: 1, flagged: 0, page_url: location.href }),
    insertNote,
  } as unknown as typeof window.tekyCopilot;
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  delete window.tekyCopilot;
});

describe("popup", () => {
  it("runs one fill at a time, however the other controls are poked", async () => {
    let answer!: (sheet: AnswerSheet) => void;
    api.answers.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    await open();
    const queue = select("queue");
    queue.value = "a1";
    queue.dispatchEvent(new Event("change"));

    button("fill").click();
    await settle();
    expect(api.answers).toHaveBeenCalledTimes(1);

    // Changing the pick re-renders, which used to bring Fill back mid-answer.
    queue.value = "a2";
    queue.dispatchEvent(new Event("change"));
    for (const id of ["fill", "send-job", "submitted", "insert", "sent", "save"]) {
      expect(button(id).disabled, id).toBe(true);
    }
    expect(queue.disabled).toBe(true);
    expect(select("drafts").disabled).toBe(true);

    // A click that slips through still doesn't start a second action.
    button("fill").disabled = false;
    button("fill").click();
    button("send-job").disabled = false;
    button("send-job").click();
    await settle();
    expect(api.answers).toHaveBeenCalledTimes(1);
    expect(api.sendListing).not.toHaveBeenCalled();

    answer({ answers: [], unanswered: [] });
    await settle();
    expect(api.filled).toHaveBeenCalledTimes(1);
    expect(api.filled).toHaveBeenCalledWith("a1", expect.anything());
    expect(button("fill").disabled).toBe(false);
    expect(queue.disabled).toBe(false);
  });

  it.each([
    ["https://www.linkedin.com/in/jordan-rivera/", true],
    ["https://linkedin.com/in/jordan-rivera", true],
    ["https://www.notlinkedin.com/in/jordan-rivera/", false],
  ])("on %s, treats the tab as the contact's profile: %s", async (url, onProfile) => {
    api.linkedinDrafts.mockResolvedValue([
      {
        draft_id: "d1",
        body: "Hi Jordan",
        note_fits: true,
        contact: {
          name: "Jordan Rivera",
          title: null,
          company: null,
          profile_url: url.replace(/notlinkedin/, "linkedin"),
        },
      },
    ]);
    await open(url);
    const drafts = select("drafts");
    drafts.value = "d1";
    drafts.dispatchEvent(new Event("change"));
    button("insert").click();
    await settle();
    expect(insertNote).toHaveBeenCalledWith("Hi Jordan", expect.objectContaining({ onProfile }));
  });

  it("says it's filling while the page fills", async () => {
    api.answers.mockResolvedValue({ answers: [], unanswered: [] });
    let finish!: (summary: unknown) => void;
    window.tekyCopilot = {
      ...window.tekyCopilot,
      fill: () => new Promise((resolve) => (finish = resolve)),
    } as unknown as typeof window.tekyCopilot;
    await open();
    const queue = select("queue");
    queue.value = "a1";
    queue.dispatchEvent(new Event("change"));

    button("fill").click();
    await settle();
    await settle();
    expect(document.getElementById("message")?.textContent).toBe("Filling…");
    expect(api.filled).not.toHaveBeenCalled();

    finish({ filled: 1, flagged: 0, page_url: location.href });
    await settle();
    expect(api.filled).toHaveBeenCalledTimes(1);
  });

  it("connects with a code from Teky and keeps all four settings", async () => {
    stored.settings = { ...LOCAL, token: "" };
    await open();
    expect(stored.Api).not.toHaveBeenCalled();
    const code = btoa(
      JSON.stringify({
        v: 1,
        url: "https://teky.example.com",
        token: "tok",
        access_id: "id.access",
        access_secret: "s3cret",
      }),
    ).replace(/=+$/, "");

    input("code").value = code;
    button("connect").click();
    await settle();
    await settle();
    expect(stored.settings).toEqual({
      baseUrl: "https://teky.example.com",
      token: "tok",
      accessId: "id.access",
      accessSecret: "s3cret",
    });
    expect(stored.Api).toHaveBeenLastCalledWith(
      "https://teky.example.com",
      "tok",
      "id.access",
      "s3cret",
    );
    expect(document.getElementById("message")?.textContent).toBe("Connected to Teky.");
    expect(document.getElementById("status")?.textContent).toBe("Connected");
    expect(input("code").value).toBe("");
  });

  it("says so when the code isn't one", async () => {
    await open();
    input("code").value = "nonsense";
    button("connect").click();
    await settle();
    expect(document.getElementById("message")?.textContent).toMatch(/connection code/);
    expect(stored.settings).toEqual(LOCAL);
  });

  it.each([
    ["https://teky.example.com/", "id.access", "s3cret"],
    ["https://other.example.com", "", ""],
  ])("saving Advanced with %s keeps Access only on the same origin", async (url, id, secret) => {
    stored.settings = {
      baseUrl: "https://teky.example.com",
      token: "tok",
      accessId: "id.access",
      accessSecret: "s3cret",
    };
    await open();
    expect(input("base-url").value).toBe("https://teky.example.com");
    input("base-url").value = url;
    input("token").value = "new";
    button("save").click();
    await settle();
    await settle();
    expect(stored.settings).toEqual({
      baseUrl: new URL(url).origin,
      token: "new",
      accessId: id,
      accessSecret: secret,
    });
  });

  it("drops the old token when only the address changes to another origin", async () => {
    stored.settings = {
      baseUrl: "https://teky.example.com",
      token: "tok",
      accessId: "id.access",
      accessSecret: "s3cret",
    };
    await open();
    input("base-url").value = "https://other.example.com";
    button("save").click();
    await settle();
    await settle();
    expect(stored.settings).toEqual({
      baseUrl: "https://other.example.com",
      token: "",
      accessId: "",
      accessSecret: "",
    });
  });

  it("still pairs by hand with Teky on this machine", async () => {
    stored.settings = { ...LOCAL, token: "" };
    await open();
    input("base-url").value = "http://127.0.0.1:8000";
    input("token").value = "typed";
    button("save").click();
    await settle();
    await settle();
    expect(stored.settings).toEqual({ ...LOCAL, baseUrl: "http://127.0.0.1:8000", token: "typed" });
    expect(document.getElementById("message")?.textContent).toBe("Connected to Teky.");
  });

  it.each([
    [{ connected: false }, /isn.t connected/],
    [{ expired: true }, /lapsed/],
    [{ expires_soon: true }, /ends soon/],
  ])("asks to reconnect Gmail when %o", async (state, text) => {
    api.me.mockResolvedValue(gmail(state));
    await open();
    const notice = document.getElementById("gmail") as HTMLElement;
    expect(notice.hidden).toBe(false);
    expect(notice.textContent).toMatch(text);
    expect(link("gmail-connect").hidden).toBe(false);
    expect(link("gmail-connect").href).toBe("http://localhost:8000/api/gmail/connect");
    expect(link("gmail-connect").target).toBe("_blank");
  });

  it("says nothing about Gmail when it's fine or in the demo", async () => {
    api.me.mockResolvedValue(gmail());
    await open();
    expect((document.getElementById("gmail") as HTMLElement).hidden).toBe(true);

    vi.resetModules();
    document.body.innerHTML =
      /<body>([\s\S]*)<\/body>/.exec(read("../public/popup.html"))?.[1] ?? "";
    api.me.mockResolvedValue(gmail({ connected: false, connect_url: null }));
    await open();
    expect((document.getElementById("gmail") as HTMLElement).hidden).toBe(true);
  });

  it("says when a newer version is out, and how to update", async () => {
    api.me.mockResolvedValue({
      ...gmail(),
      latest_version: "0.10.0",
      download_url: "http://localhost:3000/teky-copilot.zip",
    });
    await open();
    const notice = document.getElementById("update") as HTMLElement;
    expect(notice.hidden).toBe(false);
    expect(notice.textContent).toContain(
      "A new version of Teky Copilot is available (0.10.0; you have 0.2.0).",
    );
    expect(notice.textContent).toContain("same folder");
    expect(notice.textContent).toContain("reload");
    expect(link("update-download").href).toBe("http://localhost:3000/teky-copilot.zip");
    expect(link("update-download").hidden).toBe(false);
  });

  it("says nothing about updating when this version is current or newer", async () => {
    for (const latest of ["0.2.0", "0.1.9", null]) {
      vi.resetModules();
      document.body.innerHTML =
        /<body>([\s\S]*)<\/body>/.exec(read("../public/popup.html"))?.[1] ?? "";
      api.me.mockResolvedValue({
        ...gmail(),
        latest_version: latest,
        download_url: "http://localhost:3000/teky-copilot.zip",
      });
      await open();
      expect((document.getElementById("update") as HTMLElement).hidden, String(latest)).toBe(true);
    }
  });

  it("won't link a download off Teky's own host", async () => {
    api.me.mockResolvedValue({
      ...gmail(),
      latest_version: "0.3.0",
      download_url: "https://evil.test/teky-copilot.zip",
    });
    await open();
    expect((document.getElementById("update") as HTMLElement).hidden).toBe(false);
    expect(link("update-download").hidden).toBe(true);
    expect(link("update-download").hasAttribute("href")).toBe(false);
  });

  it("won't open a Gmail link that leads off Teky", async () => {
    api.me.mockResolvedValue(gmail({ expired: true, connect_url: "https://evil.test/connect" }));
    await open();
    expect((document.getElementById("gmail") as HTMLElement).hidden).toBe(false);
    expect(link("gmail-connect").hidden).toBe(true);
    expect(link("gmail-connect").hasAttribute("href")).toBe(false);
  });
});
