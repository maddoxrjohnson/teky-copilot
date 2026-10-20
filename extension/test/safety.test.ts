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

  it("never opens, moves or reloads tabs from the popup", () => {
    const source = read("../src/popup/popup.ts");
    expect(source).not.toMatch(/chrome\.tabs\.(create|update|reload|goBack|goForward)/);
    expect(source).not.toMatch(/chrome\.(alarms|webNavigation|webRequest)/);
  });
});
