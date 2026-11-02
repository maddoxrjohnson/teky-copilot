import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AnswerSheet } from "../src/types";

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

  it("hands a second Fill the one already running instead of starting another", async () => {
    document.body.innerHTML = `<form><label for="city">City</label><input id="city" /></form>`;
    await inject();
    const fields = window.tekyCopilot?.extract() ?? [];
    const sheet: AnswerSheet = {
      answers: [
        {
          field_key: "#city",
          value: "Northfield",
          source: "profile",
          confidence: 0.95,
          rationale: "",
        },
      ],
      unanswered: [],
    };
    const first = window.tekyCopilot?.fill(fields, sheet, null);
    const second = window.tekyCopilot?.fill(fields, sheet, null);
    expect(first).toBeInstanceOf(Promise);
    expect(second).toBe(first);
    expect(await first).toMatchObject({ filled: 1 });
    // Once it's done, the next click fills again.
    const third = window.tekyCopilot?.fill(fields, sheet, null);
    expect(third).not.toBe(first);
    await third;
  });
});
