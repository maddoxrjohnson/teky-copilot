import { afterEach, describe, expect, it, vi } from "vitest";

import { Api, fileName, normalizeBaseUrl, toBase64 } from "../src/api";

afterEach(() => vi.unstubAllGlobals());

describe("normalizeBaseUrl", () => {
  it("accepts the API on this machine", () => {
    expect(normalizeBaseUrl("http://localhost:8000/")).toBe("http://localhost:8000");
    expect(normalizeBaseUrl(" http://127.0.0.1:9000/api ")).toBe("http://127.0.0.1:9000");
  });

  it.each([
    "https://www.linkedin.com",
    "https://app.joinhandshake.com",
    "https://www.indeed.com",
    "https://teky.example.com",
    "file:///etc/passwd",
    "localhost:8000",
  ])("refuses %s", (url) => {
    expect(() => normalizeBaseUrl(url)).toThrow();
  });
});

describe("Api", () => {
  it("sends the pairing token and treats a 404 match as no match", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response("{}", { status: 404 }));
    vi.stubGlobal("fetch", fetch);
    const api = new Api("http://localhost:8000", "secret");

    await expect(
      api.match({ url: "https://x.test/job/1", title: null, company: null }),
    ).resolves.toBeNull();
    const [url, init] = fetch.mock.calls[0] as [URL, RequestInit];
    expect(url.toString()).toBe("http://localhost:8000/api/copilot/match");
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer secret");
    expect(init.credentials).toBe("omit");
  });

  it("won't follow a resume link off the local API", async () => {
    vi.stubGlobal("fetch", vi.fn());
    const api = new Api("http://localhost:8000", "secret");
    await expect(api.resumePdf("a1", "https://evil.test/r.pdf")).rejects.toThrow("Refusing");
  });

  it("says what Teky said when a call fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn().mockResolvedValue(Response.json({ detail: "Not approved yet" }, { status: 409 })),
    );
    await expect(new Api("http://localhost:8000", "t").submitted("a1")).rejects.toThrow(
      "Not approved yet",
    );
  });
});

it.each([
  ["attachment; filename*=utf-8''Jordan%20Rivera%20Resume.pdf", "Jordan Rivera Resume.pdf"],
  ['attachment; filename="resume.pdf"', "resume.pdf"],
  [null, null],
])("reads the resume's file name from %s", (header, name) => {
  expect(fileName(header)).toBe(name);
});

it("encodes PDF bytes for the page", () => {
  expect(toBase64(new TextEncoder().encode("%PDF").buffer)).toBe(btoa("%PDF"));
});

it("takes an empty 204 for the fill report", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 204 })));
  const api = new Api("http://localhost:8000", "t");
  await expect(
    api.filled("a1", { filled: 3, flagged: 1, page_url: "https://x.test" }),
  ).resolves.toBeUndefined();
  await expect(api.inserted("d1")).resolves.toBeUndefined();
});
