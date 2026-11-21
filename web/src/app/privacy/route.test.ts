import { describe, expect, it } from "vitest";

import { GET } from "./route";

describe("privacy policy", () => {
  it("is a self-contained HTML page", async () => {
    const response = GET();
    expect(response.status).toBe(200);
    expect(response.headers.get("content-type")).toBe("text/html; charset=utf-8");
    const body = await response.text();
    expect(body).toMatch(/^<!doctype html>/i);
    expect(body).not.toMatch(/<script/i);
    expect(body).not.toMatch(/<link\b/i);
    expect(body).not.toMatch(/(src|href)\s*=\s*["']?[^"'>\s]*\/_next/i);
  });

  it("says what the extension reads, stores and sends", async () => {
    const body = await GET().text();
    for (const text of [
      "only when you click",
      "activeTab",
      "baseUrl",
      "accessSecret",
      "only to the Teky server you paired it with",
      "no analytics, no telemetry",
      "never submits a form",
      "not sell or share data with third parties",
      "no remote code",
      "Anthropic",
      "the contact email on the Chrome Web Store listing",
      "Effective 2026-11-21",
    ]) {
      expect(body).toContain(text);
    }
  });
});
