import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ThemeToggle } from "./theme-toggle";

function mockSystemDark(initial: boolean) {
  const listeners = new Set<(event: MediaQueryListEvent) => void>();
  const query = {
    matches: initial,
    media: "(prefers-color-scheme: dark)",
    addEventListener: (_: string, fn: (event: MediaQueryListEvent) => void) => listeners.add(fn),
    removeEventListener: (_: string, fn: (event: MediaQueryListEvent) => void) =>
      listeners.delete(fn),
  };
  vi.spyOn(window, "matchMedia").mockReturnValue(query as unknown as MediaQueryList);
  return (dark: boolean) => {
    query.matches = dark;
    for (const fn of listeners) fn({ matches: dark } as MediaQueryListEvent);
  };
}

const isDark = () => document.documentElement.classList.contains("dark");

describe("ThemeToggle", () => {
  beforeEach(() => {
    localStorage.clear();
    document.documentElement.classList.remove("dark");
  });
  afterEach(() => vi.restoreAllMocks());

  it("starts on System", () => {
    mockSystemDark(false);
    render(<ThemeToggle />);
    expect(screen.getByRole("radiogroup", { name: "Theme" })).toBeVisible();
    expect(screen.getByRole("radio", { name: "System" })).toBeChecked();
  });

  it("applies and saves Dark and Light", async () => {
    mockSystemDark(false);
    render(<ThemeToggle />);
    await userEvent.click(screen.getByRole("radio", { name: "Dark" }));
    expect(isDark()).toBe(true);
    expect(localStorage.getItem("teky-theme")).toBe("dark");

    await userEvent.click(screen.getByRole("radio", { name: "Light" }));
    expect(isDark()).toBe(false);
    expect(localStorage.getItem("teky-theme")).toBe("light");
  });

  it("restores a saved choice", () => {
    mockSystemDark(false);
    localStorage.setItem("teky-theme", "dark");
    render(<ThemeToggle />);
    expect(screen.getByRole("radio", { name: "Dark" })).toBeChecked();
    expect(isDark()).toBe(true);
  });

  it("follows the OS while on System, and not otherwise", async () => {
    const setSystemDark = mockSystemDark(true);
    localStorage.setItem("teky-theme", "light");
    render(<ThemeToggle />);
    expect(isDark()).toBe(false);

    await userEvent.click(screen.getByRole("radio", { name: "System" }));
    expect(isDark()).toBe(true);
    expect(localStorage.getItem("teky-theme")).toBe("system");

    act(() => setSystemDark(false));
    expect(isDark()).toBe(false);
    act(() => setSystemDark(true));
    expect(isDark()).toBe(true);

    await userEvent.click(screen.getByRole("radio", { name: "Light" }));
    act(() => setSystemDark(true));
    expect(isDark()).toBe(false);
  });

  it("falls back to System when storage throws", () => {
    mockSystemDark(true);
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    render(<ThemeToggle />);
    expect(screen.getByRole("radio", { name: "System" })).toBeChecked();
    expect(isDark()).toBe(true);
  });
});
