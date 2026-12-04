import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { normalizeFields } from "../src/page/extract";
import type { FormField } from "../src/types";
import { load, read, scan } from "./load";

// The extension's extract.ts is a port of the script the ATS path runs through Playwright. Both
// have to read a form the same way, or the answer bank and map_answers see different questions.
// Wrapped the way form.py wraps it, which gives the script its `siteWidget` (with the page-chrome
// check spliced in, as form.py does).
const siteWidget = read("../../backend/src/teky/apply/site_widget.js").replace(
  "__PAGE_CHROME__",
  read("../../backend/src/teky/apply/page_chrome.js"),
);
const backendExtract = (0, eval)(
  `(siteWidget) => (${read("../../backend/src/teky/apply/extract_fields.js")})`,
)((0, eval)(siteWidget)) as () => FormField[];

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
  // Not smartrecruiters-oneclick: SmartRecruiters goes only through the extension, and the
  // backend script doesn't read through shadow roots.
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

// Workday's checkbox groups give their boxes no name; only a fieldset holds them together.
describe("unnamed checkboxes", () => {
  // The backend also reads Workday's listbox buttons as fields; the extension doesn't yet.
  const both = (only: (f: FormField) => boolean = () => true) => {
    document.body.innerHTML = scan().root.outerHTML;
    const ours = scan().fields;
    expect(shape(ours.filter(only))).toEqual(shape(normalizeFields(backendExtract()).filter(only)));
    return ours;
  };

  it("are one question under a legend one fieldset further out", () => {
    load("workday-checkbox-group");
    const [group, agree] = both();
    expect(group).toMatchObject({
      label: "Type of employment desired",
      kind: "checkbox",
      required: true,
      options: ["Full-time", "Part-time", "Temporary"],
      current_value: [],
    });
    expect(group?.key).toBe(
      "#primaryQuestionnaire--efd98b124a801001fb871542cc8a0004 input[type=checkbox]",
    );
    expect(agree).toMatchObject({
      label: "I agree to the terms",
      options: ["I agree to the terms"],
    });
  });

  it.each([
    [
      "no legend",
      "<fieldset><div><input type=checkbox id=a><label for=a>I agree to the privacy policy" +
        "</label></div><div><input type=checkbox id=b><label for=b>Send me job alerts by SMS" +
        "</label></div></fieldset>",
    ],
    [
      "two alike",
      "<fieldset><legend>Consent</legend><div><input type=checkbox id=a>" +
        "<label for=a>Yes</label></div><div><input type=checkbox id=b>" +
        "<label for=b>Yes</label></div></fieldset>",
    ],
    [
      "a dropdown beside them",
      "<fieldset><legend>Preferences</legend><button type=button aria-haspopup=listbox>" +
        "Select One</button><div><input type=checkbox id=a><label for=a>Remote</label></div>" +
        "<div><input type=checkbox id=b><label for=b>Relocate</label></div></fieldset>",
    ],
  ])("stay apart with %s", (_, html) => {
    document.body.innerHTML = `<form>${html}</form>`;
    const fields = both((f) => f.kind === "checkbox");
    expect(fields.filter((f) => f.kind === "checkbox").map((f) => f.options.length)).toEqual([
      1, 1,
    ]);
  });

  it("make one group per nested fieldset", () => {
    document.body.innerHTML =
      "<form><fieldset><legend>Where could you work?</legend>" +
      "<div><input type=checkbox id=r><label for=r>Remote</label></div>" +
      "<fieldset><legend>US offices</legend>" +
      "<div><input type=checkbox id=n><label for=n>New York</label></div>" +
      "<div><input type=checkbox id=b><label for=b>Boston</label></div></fieldset></fieldset></form>";
    const fields = both();
    expect(fields.flatMap((f) => f.options).sort()).toEqual(["Boston", "New York", "Remote"]);
    expect(fields.map((f) => [f.label, f.options])).toContainEqual([
      "US offices",
      ["New York", "Boston"],
    ]);
  });
});

it("a radio group's own label beats a section legend further out", () => {
  document.body.innerHTML =
    "<form><fieldset><legend>Voluntary Self-Identification</legend><fieldset>" +
    "<div role=radiogroup aria-labelledby=q><span id=q>What is your gender?</span>" +
    "<input type=radio name=g id=m><label for=m>Male</label>" +
    "<input type=radio name=g id=f><label for=f>Female</label></div></fieldset></fieldset></form>";
  document.body.innerHTML = scan().root.outerHTML;
  const [gender] = scan().fields;
  expect(gender?.label).toBe("What is your gender?");
  expect(shape(scan().fields)).toEqual(shape(normalizeFields(backendExtract())));
});
