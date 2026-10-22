import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const inject = () => import("../src/page/inject");
const proto = Object.getPrototypeOf(window) as object;

beforeEach(() => vi.resetModules());
afterEach(() => {
  delete window.tekyCopilot;
  delete (proto as { tekyCopilot?: unknown }).tekyCopilot;
});

describe("inject", () => {
  it("isn't fooled by a page element named tekyCopilot", async () => {
    document.body.innerHTML = `<form id="tekyCopilot"><input name="extract" /></form>`;
    // Browsers expose elements by id on window through its prototype chain; jsdom doesn't.
    Object.defineProperty(proto, "tekyCopilot", {
      configurable: true,
      get: () => document.getElementById("tekyCopilot"),
    });
    expect(window.tekyCopilot).toBeInstanceOf(HTMLFormElement);

    await inject();
    expect(typeof window.tekyCopilot?.extract).toBe("function");
    expect(window.tekyCopilot?.extract()).toEqual([expect.objectContaining({ kind: "text" })]);
  });

  it("keeps the first injection on a second click", async () => {
    await inject();
    const first = window.tekyCopilot;
    expect(typeof first?.fill).toBe("function");
    vi.resetModules();
    await inject();
    expect(window.tekyCopilot).toBe(first);
  });
});
