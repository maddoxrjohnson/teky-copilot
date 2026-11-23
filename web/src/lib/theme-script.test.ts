import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { THEME_INIT_SCRIPT } from "./theme-script";

function mockSystemDark(dark: boolean) {
  vi.spyOn(window, "matchMedia").mockReturnValue({ matches: dark } as MediaQueryList);
}

const run = () => new Function(THEME_INIT_SCRIPT)();
const isDark = () => document.documentElement.classList.contains("dark");

describe("THEME_INIT_SCRIPT", () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.classList.remove("dark");
  });
  afterEach(() => vi.restoreAllMocks());

  it("applies a saved dark choice over a light OS", () => {
    mockSystemDark(false);
    localStorage.setItem("teky-theme", "dark");
    run();
    expect(isDark()).toBe(true);
  });

  it("applies a saved light choice over a dark OS", () => {
    mockSystemDark(true);
    document.documentElement.classList.add("dark");
    localStorage.setItem("teky-theme", "light");
    run();
    expect(isDark()).toBe(false);
  });

  it("follows a dark OS with no saved choice", () => {
    mockSystemDark(true);
    run();
    expect(isDark()).toBe(true);
  });

  it("falls back to the OS when storage throws", () => {
    mockSystemDark(true);
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(run).not.toThrow();
    expect(isDark()).toBe(true);
  });
});
