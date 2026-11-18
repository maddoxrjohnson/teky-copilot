// Undefined outside the extension, as in unit tests that build an Api without a chrome stub.
export function runningVersion(): string | null {
  return globalThis.chrome?.runtime?.getManifest?.().version ?? null;
}

// Numeric per part, so 0.10.0 is newer than 0.9.1.
export function isNewer(latest: string, installed: string): boolean {
  const a = latest.split(".").map(Number);
  const b = installed.split(".").map(Number);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const diff = (a[i] ?? 0) - (b[i] ?? 0);
    if (diff !== 0) return diff > 0;
  }
  return false;
}
