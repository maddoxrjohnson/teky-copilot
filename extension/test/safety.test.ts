import { readdirSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

import { read } from "./load";

const sources = (dir: string) =>
  readdirSync(resolve(import.meta.dirname, dir)).map((name) => ({
    name,
    source: read(`${dir}/${name}`),
  }));

const bodyOf = (source: string, name: string) => {
  const start = source.indexOf(`function ${name}`);
  const end = source.indexOf("\n}\n", start);
  expect(start).toBeGreaterThan(-1);
  return source.slice(start + `function ${name}`.length, end);
};

const setCheckedBody = (source: string) => bodyOf(source, "setChecked");
const pressOptionBody = (source: string) => bodyOf(source, "pressOption");

// The only places fill.ts may press anything.
const PRESSES = ["setChecked", "pressOption", "clickLike", "pressRadio", "openMenu", "closeMenu"];
const withoutPresses = (source: string) =>
  PRESSES.reduce((rest, name) => rest.replace(bodyOf(source, name), ""), source);

const BANNED = [
  /\.click\(/,
  /\.submit\(/,
  /requestSubmit/,
  /scrollIntoView|scrollTo|scrollBy/,
  /location\.(assign|replace|href\s*=)/,
  /\bfetch\(|XMLHttpRequest|sendBeacon|WebSocket/,
  /setInterval|MutationObserver/,
];
const EVENTS = /new MouseEvent|new PointerEvent|KeyboardEvent/;

describe("what the extension's code can do", () => {
  it("keeps code that runs in the page from clicking, navigating, scrolling or calling out", () => {
    const banned = [...BANNED, EVENTS];
    for (const { name, source } of sources("../src/page")) {
      const checked = name === "fill.ts" ? withoutPresses(source) : source;
      for (const pattern of banned) expect(checked, `${name} uses ${pattern}`).not.toMatch(pattern);
    }
  });

  it("clicks only to pick a radio or checkbox input", () => {
    const source = read("../src/page/fill.ts");
    const body = setCheckedBody(source);
    expect(body).toMatch(/^\(input: HTMLInputElement, checked: boolean\)/);
    expect(body).toContain('if (input.type !== "radio" && input.type !== "checkbox") return;');
    expect(body.match(/\.click\(/g)).toHaveLength(1);
    expect(withoutPresses(source)).not.toMatch(/\.click\(/);
  });

  it("presses only a menu's option, the way a person's click arrives", () => {
    const body = pressOptionBody(read("../src/page/fill.ts"));
    expect(body).toMatch(/^\(option: Element\)/);
    expect(body).toMatch(/^\(option: Element\): boolean \{/);
    // Pressed, a button would send its form, a link would open and a label would click its control.
    expect(body).toContain('option.getAttribute("role") !== "option" ||');
    expect(body).toContain(
      [
        "(option instanceof HTMLButtonElement",
        '      ? option.type !== "button"',
        '      : option.matches("a[href], input, label, select, summary")) ||',
        '    around(option, "button, a[href], input, label, select, summary")',
      ].join("\n"),
    );
    expect(body.match(/around\(/g)).toHaveLength(1);
    expect(body.match(/\.matches\(/g)).toHaveLength(1);
    // The only walk away from the option is up, to see what's around it.
    expect(body).not.toMatch(/parentElement|\.closest\(/);
    expect(body).not.toMatch(
      /\.click\(|\.submit\(|KeyboardEvent|querySelector|parentNode|offsetParent/,
    );
    expect(body.match(/option\.dispatchEvent\(/g)).toHaveLength(5);
    expect(body.match(/dispatchEvent\(/g)).toHaveLength(5);
  });

  it("presses only an ARIA radio or a dropdown's text box, besides a menu's option", () => {
    const source = read("../src/page/fill.ts");
    // clickLike is only for these two.
    expect(source.match(/clickLike\(/g)).toHaveLength(3);
    const radio = bodyOf(source, "pressRadio");
    expect(radio).toMatch(/^\(radio: Element\): boolean \{/);
    expect(radio).toContain('radio.getAttribute("role") !== "radio" ||');
    expect(radio).toContain('radio.matches("button, a[href], input, label, select, summary") ||');
    expect(radio).toContain('around(radio, "button, a[href], input, label, select, summary")');
    expect(radio.match(/clickLike\(radio\)/g)).toHaveLength(1);
    const open = bodyOf(source, "openMenu");
    expect(open).toMatch(/^\(input: HTMLInputElement\): boolean \{/);
    expect(open).toContain('!["text", "search"].includes(input.type) ||');
    expect(open).toContain('around(input, "button, a[href], label, summary")');
    expect(open.match(/clickLike\(input\)/g)).toHaveLength(1);
    const close = bodyOf(source, "closeMenu");
    expect(close).toContain('key: "Escape"');
    expect(close.match(/dispatchEvent\(/g)).toHaveLength(1);
    expect(close).not.toMatch(/MouseEvent|PointerEvent|\.click\(/);
    // Nor do these do anything else the rest of the page code mustn't.
    const dispatches = { clickLike: 5, pressRadio: 0, openMenu: 0, closeMenu: 1 };
    for (const [name, count] of Object.entries(dispatches)) {
      const body = bodyOf(source, name);
      for (const pattern of BANNED) expect(body, `${name} uses ${pattern}`).not.toMatch(pattern);
      expect(body.match(/dispatchEvent\(/g) ?? [], name).toHaveLength(count);
    }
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
