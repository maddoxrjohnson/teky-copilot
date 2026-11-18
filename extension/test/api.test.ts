import { afterEach, describe, expect, it, vi } from "vitest";

import { Api, fileName, normalizeBaseUrl, parseConnectionCode, toBase64 } from "../src/api";

afterEach(() => vi.unstubAllGlobals());

describe("normalizeBaseUrl", () => {
  it("accepts the API on this machine", () => {
    expect(normalizeBaseUrl("http://localhost:8000/")).toBe("http://localhost:8000");
    expect(normalizeBaseUrl(" http://127.0.0.1:9000/api ")).toBe("http://127.0.0.1:9000");
    expect(normalizeBaseUrl("http://[::1]:8000")).toBe("http://[::1]:8000");
  });

  it("accepts a Teky on another machine over https", () => {
    expect(normalizeBaseUrl("https://teky.example.com/api/")).toBe("https://teky.example.com");
  });

  it.each([
    "https://www.linkedin.com",
    "https://app.joinhandshake.com",
    "https://www.indeed.com",
    "http://teky.example.com",
    "http://192.168.1.20:8000",
    "https://user:pass@teky.example.com",
    "http://user@localhost:8000",
    "file:///etc/passwd",
    "localhost:8000",
  ])("refuses %s", (url) => {
    expect(() => normalizeBaseUrl(url)).toThrow();
  });

  it("says to use https for another machine", () => {
    expect(() => normalizeBaseUrl("http://teky.example.com")).toThrow("https://");
  });
});

const encode = (value: unknown, pad = false) => {
  const code = btoa(JSON.stringify(value)).replace(/\+/g, "-").replace(/\//g, "_");
  return pad ? code : code.replace(/=+$/, "");
};

describe("parseConnectionCode", () => {
  const access = { access_id: "id.access", access_secret: "s3cret?>" };

  it.each([false, true])("reads a code with Access credentials (padded: %s)", (pad) => {
    const code = encode({ v: 1, url: "https://teky.example.com", token: "tok", ...access }, pad);
    expect(parseConnectionCode(`  ${code}\n`)).toEqual({
      baseUrl: "https://teky.example.com",
      token: "tok",
      accessId: "id.access",
      accessSecret: "s3cret?>",
    });
  });

  it("reads a code without Access credentials", () => {
    expect(
      parseConnectionCode(encode({ v: 1, url: "http://localhost:8000/", token: "t" })),
    ).toEqual({ baseUrl: "http://localhost:8000", token: "t", accessId: "", accessSecret: "" });
  });

  it.each([
    ["garbage", "not a code!"],
    ["not JSON", btoa("hello").replace(/=+$/, "")],
    ["a JSON list", encode([1])],
    ["the wrong version", encode({ v: 2, url: "https://teky.example.com", token: "t" })],
    ["no token", encode({ v: 1, url: "https://teky.example.com" })],
    ["an empty token", encode({ v: 1, url: "https://teky.example.com", token: "" })],
    [
      "one Access field",
      encode({ v: 1, url: "https://teky.example.com", token: "t", access_id: "id" }),
    ],
    [
      "a non-string Access field",
      encode({
        v: 1,
        url: "https://teky.example.com",
        token: "t",
        access_id: "id",
        access_secret: 1,
      }),
    ],
  ])("refuses %s", (_name, code) => {
    expect(() => parseConnectionCode(code)).toThrow("connection code");
  });

  it("says what's wrong with the address in a code for plain http off this machine", () => {
    const code = encode({ v: 1, url: "http://teky.example.com", token: "t" });
    expect(() => parseConnectionCode(code)).toThrow("https://");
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

  it("matches a listing to its job and puts the description to it", async () => {
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(new Response("{}", { status: 404 }))
      .mockResolvedValueOnce(Response.json({ job_id: "j1", chars: 300, rescore_queued: true }));
    vi.stubGlobal("fetch", fetch);
    const api = new Api("http://localhost:8000", "secret");

    await expect(
      api.matchJob({ url: "https://x.test/job/1", title: null, company: null }),
    ).resolves.toBeNull();
    await api.sendDescription("j1", "The posting.", "https://x.test/job/1");

    const [matchUrl] = fetch.mock.calls[0] as [URL, RequestInit];
    expect(matchUrl.toString()).toBe("http://localhost:8000/api/copilot/jobs/match");
    const [url, init] = fetch.mock.calls[1] as [URL, RequestInit];
    expect(url.toString()).toBe("http://localhost:8000/api/copilot/jobs/j1/description");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({
      text: "The posting.",
      page_url: "https://x.test/job/1",
    });
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer secret");
  });

  it("sends the page the user is on and keeps the error code Teky answers with", async () => {
    const sent = { outcome: "sent", job_id: "j1" };
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(Response.json(sent))
      .mockResolvedValueOnce(
        Response.json({ detail: "too short", code: "description_too_short" }, { status: 422 }),
      );
    vi.stubGlobal("fetch", fetch);
    const api = new Api("http://localhost:8000", "secret");
    const listing = {
      url: "https://www.linkedin.com/jobs/view/1/",
      title: "Platform Engineer",
      company: "Brindle Systems",
      location: "Columbus, OH",
      text: "The posting.",
      apply: { kind: "external" as const, url: null },
      job_id: null,
      confirmed: false,
    };

    await expect(api.sendListing(listing)).resolves.toEqual(sent);
    const [url, init] = fetch.mock.calls[0] as [URL, RequestInit];
    expect(url.toString()).toBe("http://localhost:8000/api/copilot/jobs");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual(listing);
    await expect(api.sendListing(listing)).rejects.toMatchObject({
      status: 422,
      code: "description_too_short",
    });
  });

  it("sends Cloudflare Access credentials only when it has both", async () => {
    const fetch = vi.fn().mockImplementation(async () => Response.json({}));
    vi.stubGlobal("fetch", fetch);
    await new Api("https://teky.example.com", "t", "id.access", "s3cret").me();
    await new Api("https://teky.example.com", "t", "id.access", "").me();
    await new Api("http://localhost:8000", "t").me();

    const headers = fetch.mock.calls.map(([, init]) => new Headers((init as RequestInit).headers));
    expect(headers[0]?.get("CF-Access-Client-Id")).toBe("id.access");
    expect(headers[0]?.get("CF-Access-Client-Secret")).toBe("s3cret");
    for (const h of headers.slice(1)) {
      expect(h.get("CF-Access-Client-Id")).toBeNull();
      expect(h.get("CF-Access-Client-Secret")).toBeNull();
    }
  });

  it("tells Teky which version of the extension is running", async () => {
    const fetch = vi.fn().mockImplementation(async () => Response.json({}));
    vi.stubGlobal("fetch", fetch);
    vi.stubGlobal("chrome", { runtime: { getManifest: () => ({ version: "0.2.0" }) } });
    await new Api("http://localhost:8000", "t").me();

    const [, init] = fetch.mock.calls[0] as [URL, RequestInit];
    expect(new Headers(init.headers).get("X-Teky-Copilot-Version")).toBe("0.2.0");
  });

  // A Teky from before the header refuses its preflight, which fetch reports as a network error.
  it("asks again without the version when Teky won't take it", async () => {
    const fetch = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockImplementation(async () => Response.json({ ok: true }));
    vi.stubGlobal("fetch", fetch);
    vi.stubGlobal("chrome", { runtime: { getManifest: () => ({ version: "0.2.0" }) } });

    await expect(new Api("http://localhost:8000", "t").me()).resolves.toEqual({ ok: true });
    const headers = fetch.mock.calls.map(([, init]) => new Headers((init as RequestInit).headers));
    expect(headers).toHaveLength(2);
    expect(headers[0]?.get("X-Teky-Copilot-Version")).toBe("0.2.0");
    expect(headers[1]?.get("X-Teky-Copilot-Version")).toBeNull();
    expect(headers[1]?.get("Authorization")).toBe("Bearer t");
  });

  it("never sends a write twice, and leaves the version off once Teky refused it", async () => {
    const fetch = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));
    vi.stubGlobal("fetch", fetch);
    vi.stubGlobal("chrome", { runtime: { getManifest: () => ({ version: "0.2.0" }) } });
    const api = new Api("http://localhost:8000", "t");

    await expect(api.submitted("a1")).rejects.toThrow("Can't reach Teky");
    expect(fetch).toHaveBeenCalledTimes(1);

    fetch
      .mockReset()
      .mockRejectedValueOnce(new TypeError("Failed to fetch"))
      .mockImplementation(async () => Response.json({ ok: true }));
    await api.me();
    await api.submitted("a1");
    const last = new Headers((fetch.mock.calls.at(-1)?.[1] as RequestInit).headers);
    expect(last.get("X-Teky-Copilot-Version")).toBeNull();
  });

  it("never follows a redirect, and says Access turned it away", async () => {
    const redirected = { ok: false, status: 0, type: "opaqueredirect" } as Response;
    const fetch = vi.fn().mockResolvedValue(redirected);
    vi.stubGlobal("fetch", fetch);
    const api = new Api("https://teky.example.com", "t", "id.access", "wrong");

    await expect(api.me()).rejects.toMatchObject({
      status: 0,
      message: expect.stringMatching(/Cloudflare Access.*connection code/s),
    });
    expect((fetch.mock.calls[0] as [URL, RequestInit])[1].redirect).toBe("manual");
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
