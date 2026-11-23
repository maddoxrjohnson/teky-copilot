"use client";

import { useEffect, useSyncExternalStore } from "react";

import { DARK_QUERY, THEME_STORAGE_KEY as STORAGE_KEY, type Theme } from "./theme-script";

const listeners = new Set<() => void>();

function readTheme(): Theme {
  try {
    const saved = localStorage.getItem(STORAGE_KEY);
    return saved === "light" || saved === "dark" ? saved : "system";
  } catch {
    return "system";
  }
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  const onStorage = (event: StorageEvent) => {
    if (event.key === STORAGE_KEY) listener();
  };
  window.addEventListener("storage", onStorage);
  return () => {
    listeners.delete(listener);
    window.removeEventListener("storage", onStorage);
  };
}

// Holds the choice when storage is blocked, so it still applies until reload.
let unsaved: Theme | null = null;

function setTheme(theme: Theme) {
  try {
    localStorage.setItem(STORAGE_KEY, theme);
    unsaved = null;
  } catch {
    unsaved = theme;
  }
  for (const listener of listeners) listener();
}

function snapshot() {
  return unsaved ?? readTheme();
}

// Read-only, for anything that only needs the choice (the toaster), so the class is applied once.
export function useThemeChoice(): Theme {
  return useSyncExternalStore(subscribe, snapshot, () => "system" as const);
}

export function useTheme() {
  const theme = useThemeChoice();

  useEffect(() => {
    const root = document.documentElement;
    if (theme !== "system") {
      root.classList.toggle("dark", theme === "dark");
      return;
    }
    const query = window.matchMedia(DARK_QUERY);
    const apply = () => root.classList.toggle("dark", query.matches);
    apply();
    query.addEventListener("change", apply);
    return () => query.removeEventListener("change", apply);
  }, [theme]);

  return [theme, setTheme] as const;
}
