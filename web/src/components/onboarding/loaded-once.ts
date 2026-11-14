import { useState } from "react";

/**
 * What a step's form starts from, worked out once when its queries first settle. Later refetches,
 * failed or not, never re-seed or unmount a form he may be typing in.
 */
export function useLoadedOnce<T>(ready: boolean, load: () => T): T | null {
  const [loaded, setLoaded] = useState<{ value: T } | null>(null);
  if (loaded) return loaded.value;
  if (!ready) return null;
  const value = load();
  setLoaded({ value });
  return value;
}
