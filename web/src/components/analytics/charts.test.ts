import { describe, expect, it } from "vitest";

import { niceMax } from "./charts";

describe("niceMax", () => {
  it("keeps every tick on a whole count", () => {
    for (const value of [0, 3, 5, 7, 9, 13, 70, 95, 130]) {
      const top = niceMax(value);
      expect(top).toBeGreaterThanOrEqual(value);
      expect(Number.isInteger(top / 2)).toBe(true);
    }
    expect(niceMax(7)).toBe(8);
  });
});
