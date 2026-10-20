import { describe, expect, it } from "vitest";

import { read } from "./load";

const manifest = JSON.parse(read("../public/manifest.json")) as Record<string, unknown>;

describe("manifest", () => {
  it("never runs anything on a page by itself", () => {
    expect(manifest.content_scripts).toBeUndefined();
    expect(manifest.background).toBeUndefined();
    expect(manifest.externally_connectable).toBeUndefined();
    expect(manifest.web_accessible_resources).toBeUndefined();
  });

  it("asks for nothing beyond the clicked tab and storage", () => {
    expect(manifest.permissions).toEqual(["activeTab", "scripting", "storage"]);
    for (const risky of ["tabs", "webRequest", "cookies", "history", "<all_urls>"]) {
      expect(manifest.permissions).not.toContain(risky);
    }
    expect(manifest.optional_permissions).toBeUndefined();
    expect(manifest.optional_host_permissions).toBeUndefined();
  });

  // The local API lets the extension in by CORS, so it needs no host access at all: not to the
  // job boards, and not to other services on this machine.
  it("has no standing access to any host", () => {
    expect(manifest.host_permissions).toBeUndefined();
  });
});
