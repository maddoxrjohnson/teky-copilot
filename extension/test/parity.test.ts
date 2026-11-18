import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { normalizeFields } from "../src/page/extract";
import type { FormField } from "../src/types";
import { load, read, scan } from "./load";

// The extension's extract.ts is a port of the script the ATS path runs through Playwright. Both
// have to read a form the same way, or the answer bank and map_answers see different questions.
// Wrapped the way form.py wraps it, which gives the script its `siteWidget`.
const backendExtract = (0, eval)(
  `(siteWidget) => (${read("../../backend/src/teky/apply/extract_fields.js")})`,
)((0, eval)(read("../../backend/src/teky/apply/site_widget.js"))) as () => FormField[];

// jsdom has no checkVisibility, which the backend script relies on.
function visible(el: Element) {
  for (let node: Element | null = el; node; node = node.parentElement) {
    if (node instanceof HTMLElement && node.hidden) return false;
    const style = getComputedStyle(node);
    if (style.display === "none") return false;
    if (node === el && style.visibility === "hidden") return false;
  }
  return true;
}
const native = Element.prototype.checkVisibility;
beforeAll(() => {
  Element.prototype.checkVisibility = function (this: Element) {
    return visible(this);
  };
});
afterAll(() => {
  Element.prototype.checkVisibility = native;
});

const shape = (fields: FormField[]) =>
  fields.map(({ key, label, kind, required, options, option_keys, current_value }) => ({
    key,
    label,
    kind,
    required,
    options,
    option_keys,
    current_value,
  }));

describe("extract.ts and the backend's extract_fields.js", () => {
  it.each(["linkedin-easy-apply", "handshake-apply-modal", "indeed-apply"])(
    "read %s the same way",
    (fixture) => {
      load(fixture);
      // The backend reads the whole page; give it only the form the extension would scope to.
      document.body.innerHTML = scan().root.outerHTML;

      const ours = scan().fields;
      const theirs = normalizeFields(backendExtract());

      expect(ours.length).toBeGreaterThan(3);
      expect(shape(ours)).toEqual(shape(theirs));
    },
  );
});
