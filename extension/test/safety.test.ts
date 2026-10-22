import { readdirSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import { read } from "./load";

const sources = (dir: string) =>
  readdirSync(resolve(import.meta.dirname, dir)).map((name) => ({
    name,
    source: read(`${dir}/${name}`),
  }));

const setCheckedBody = (source: string) => {
  const start = source.indexOf("function setChecked");
  const end = source.indexOf("\n}\n", start);
  expect(start).toBeGreaterThan(-1);
  return source.slice(start + "function setChecked".length, end);
};

const withoutSetChecked = (source: string) => source.replace(setCheckedBody(source), "");

describe("what the extension's code can do", () => {
  it("keeps code that runs in the page from clicking, navigating, scrolling or calling out", () => {
    const banned = [
      /\.click\(/,
      /\.submit\(/,
      /requestSubmit/,
      /scrollIntoView|scrollTo|scrollBy/,
      /location\.(assign|replace|href\s*=)/,
      /\bfetch\(|XMLHttpRequest|sendBeacon|WebSocket/,
      /setInterval|MutationObserver/,
      /new MouseEvent|new PointerEvent|KeyboardEvent/,
    ];
    for (const { name, source } of sources("../src/page")) {
      const checked = name === "fill.ts" ? withoutSetChecked(source) : source;
      for (const pattern of banned) expect(checked, `${name} uses ${pattern}`).not.toMatch(pattern);
    }
  });

  it("clicks only to pick a radio or checkbox input", () => {
    const source = read("../src/page/fill.ts");
    const body = setCheckedBody(source);
    expect(body).toMatch(/^\(input: HTMLInputElement, checked: boolean\)/);
    expect(body).toContain('if (input.type !== "radio" && input.type !== "checkbox") return;');
    expect(body.match(/\.click\(/g)).toHaveLength(1);
    expect(withoutSetChecked(source)).not.toMatch(/\.click\(/);
  });

  it("reads a listing's description and nothing else off the page", () => {
    const source = read("../src/page/description.ts");
    const banned = [
      /\.value\b|\.checked\b|\.files\b/,
      /document\.cookie|localStorage|sessionStorage|indexedDB/,
      /\blocation\b|history\.|window\.open/,
      /\.click\(|dispatchEvent|\.focus\(/,
      /\bfetch\(|XMLHttpRequest|sendBeacon|import\(/,
      /setTimeout|setInterval|MutationObserver|requestAnimationFrame/,
    ];
    for (const pattern of banned) expect(source, `uses ${pattern}`).not.toMatch(pattern);
    // Imports only the read-only helpers it shares with the field extractor.
    expect(source.match(/^import .*$/gm)).toEqual(['import { clean, shown } from "./extract";']);
  });

  it("reads a listing's place and apply button without pressing or following either", () => {
    const source = read("../src/page/listing.ts");
    const banned = [
      /\.value\b|\.checked\b|\.files\b/,
      /document\.cookie|localStorage|sessionStorage|indexedDB/,
      // Selectors name "location"; the page's own location object is what mustn't be touched.
      /\blocation\s*[.=[]|document\.location|history\.|window\.open|\.href\s*=/,
      /\.click\(|dispatchEvent|\.focus\(/,
      /\bfetch\(|XMLHttpRequest|sendBeacon|import\(/,
      /setTimeout|setInterval|MutationObserver|requestAnimationFrame/,
    ];
    for (const pattern of banned) expect(source, `uses ${pattern}`).not.toMatch(pattern);
    expect(source.match(/^import .*$/gm)).toEqual([
      'import type { ApplyButton } from "../types";',
      'import { clean, shown } from "./extract";',
    ]);
  });

  it("sends a job's description only when its button is clicked", () => {
    const source = read("../src/popup/popup.ts");
    expect(source.match(/\bsendJob\b/g)).toHaveLength(2);
    expect(source).toContain(
      'sendJobButton.addEventListener("click", () => void busy(sendJobButton, sendJob));',
    );
    expect(source.match(/describeListing/g)).toHaveLength(1);
  });

  it("never opens, moves or reloads tabs from the popup", () => {
    const source = read("../src/popup/popup.ts");
    expect(source).not.toMatch(/chrome\.tabs\.(create|update|reload|goBack|goForward)/);
    expect(source).not.toMatch(/chrome\.(alarms|webNavigation|webRequest)/);
  });
});
