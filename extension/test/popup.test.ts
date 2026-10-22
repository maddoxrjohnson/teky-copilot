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
  me: vi.fn(),
  queue: vi.fn(),
  linkedinDrafts: vi.fn(),
  match: vi.fn(),
  answers: vi.fn(),
  filled: vi.fn(),
  sendListing: vi.fn(),
}));

vi.mock("../src/api", () => ({
  Api: vi.fn(function () {
    return api;
  }),
  ApiError: class extends Error {},
  loadSettings: async () => ({ baseUrl: "http://localhost:8000", token: "secret" }),
  saveSettings: async () => undefined,
}));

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
const select = (id: string) => document.getElementById(id) as HTMLSelectElement;

beforeEach(async () => {
  vi.resetModules();
  document.body.innerHTML = /<body>([\s\S]*)<\/body>/.exec(read("../public/popup.html"))?.[1] ?? "";
  api.me.mockResolvedValue({});
  api.queue.mockResolvedValue([app("a1"), app("a2")]);
  api.linkedinDrafts.mockResolvedValue([]);
  api.match.mockResolvedValue(null);
  api.filled.mockResolvedValue(undefined);
  window.tekyCopilot = {
    extract: () => [field],
    fill: () => ({ filled: 1, flagged: 0, page_url: location.href }),
  } as unknown as typeof window.tekyCopilot;
  vi.stubGlobal("chrome", {
    tabs: { query: async () => [{ id: 7, url: "https://boards.example.com/job/1" }] },
    storage: { session: { get: async () => ({}), set: async () => undefined } },
    scripting: {
      executeScript: async ({ func, args }: { func?: (...a: unknown[]) => unknown; args?: [] }) =>
        func ? [{ result: func(...(args ?? [])) }] : [],
    },
  });
  await import("../src/popup/popup");
  await settle();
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
});
