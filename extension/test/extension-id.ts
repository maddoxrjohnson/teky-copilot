import { createHash } from "node:crypto";

// How Chrome names an extension: the first 32 hex digits of a SHA-256, spelled with a-p. A packed
// extension, or an unpacked one whose manifest has a key, hashes the key; otherwise the folder path.
export function extensionId(source: Buffer | string): string {
  const hex = createHash("sha256").update(source).digest("hex").slice(0, 32);
  return [...hex].map((c) => String.fromCharCode(97 + parseInt(c, 16))).join("");
}

export function idFromKey(key: string): string {
  return extensionId(Buffer.from(key, "base64"));
}
