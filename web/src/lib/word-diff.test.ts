import { describe, expect, it } from "vitest";

import { diffWords } from "./word-diff";

describe("diffWords", () => {
  it("marks the words that changed on each side", () => {
    expect(diffWords("Built a job search agent", "Built an autonomous job search agent")).toEqual({
      before: [
        { text: "Built ", changed: false },
        { text: "a ", changed: true },
        { text: "job search agent", changed: false },
      ],
      after: [
        { text: "Built ", changed: false },
        { text: "an autonomous ", changed: true },
        { text: "job search agent", changed: false },
      ],
    });
  });

  it("matches a word whatever whitespace follows it", () => {
    const { before, after } = diffWords("Cut latency by 40%", "Cut latency by 40% with caching");
    expect(before).toEqual([{ text: "Cut latency by 40%", changed: false }]);
    expect(after).toEqual([
      { text: "Cut latency by 40% ", changed: false },
      { text: "with caching", changed: true },
    ]);
  });

  it("gives back both strings exactly", () => {
    const original = "  Built a  service in Go";
    const rewrite = "Built a rate limiting service, in Go and Redis";
    const { before, after } = diffWords(original, rewrite);
    expect(before.map((s) => s.text).join("")).toBe(original);
    expect(after.map((s) => s.text).join("")).toBe(rewrite);
  });

  it("handles empty sides", () => {
    expect(diffWords("", "new text")).toEqual({
      before: [],
      after: [{ text: "new text", changed: true }],
    });
  });
});
