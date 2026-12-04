import { describe, expect, it } from "vitest";

import { findScope } from "../src/page/extract";
import { fill } from "../src/page/fill";
import type { Answer, FormField } from "../src/types";
import { load, loadShadow, scan } from "./load";

const RESUME = { name: "Jordan Rivera Resume.pdf", base64: btoa("%PDF-1.7 synthetic") };

const answer = (field_key: string, value: Answer["value"]): Answer => ({
  field_key,
  value,
  source: "profile",
  confidence: 0.95,
  rationale: "",
});

const byLabel = (fields: FormField[]) => Object.fromEntries(fields.map((f) => [f.label, f]));

// The control behind a light-DOM host, however many shadow roots down.
function inner<T extends Element>(host: string, selector: string): T {
  const roots: ParentNode[] = [document.querySelector(host)?.shadowRoot ?? document];
  for (const root of roots) {
    const found = root.querySelector<T>(selector);
    if (found) return found;
    for (const el of root.querySelectorAll("*")) if (el.shadowRoot) roots.push(el.shadowRoot);
  }
  throw new Error(`no ${selector} under ${host}`);
}

describe("controls inside open shadow roots", () => {
  it("scopes to the form component on a page with no <form>", () => {
    loadShadow("smartrecruiters-oneclick");
    expect(findScope()?.localName).toBe("oc-oneclick-form");
  });

  it("reads SmartRecruiters' one-click form", () => {
    loadShadow("smartrecruiters-oneclick");
    const fields = scan().fields;
    expect(fields.map((f) => [f.label, f.kind, f.required])).toEqual([
      ["Easy Apply", "file", false],
      ["Upload profile image", "file", false],
      ["First name", "text", true],
      ["Last name", "text", true],
      ["Email", "email", true],
      ["Confirm your email", "email", true],
      ["City", "combobox", false],
      ["Phone number", "tel", false],
      ["LinkedIn", "text", false],
      ["Website", "text", false],
      ["Resume", "file", false],
      ["Let the company know about your interest working there", "textarea", false],
    ]);
    const f = byLabel(fields);
    expect(f["First name"]?.section).toBe("Personal information");
    expect(f.LinkedIn?.section).toBe("Your Profiles");
    expect(new Set(fields.map((x) => x.key)).size).toBe(fields.length);
  });

  it("fills them with events that reach the page outside the shadow root", async () => {
    loadShadow("smartrecruiters-oneclick");
    const heard: string[] = [];
    const host = document.querySelector("oc-input[formcontrolname=firstName]");
    host?.addEventListener("input", () => heard.push("input"));
    host?.addEventListener("change", () => heard.push("change"));

    const found = scan();
    const f = byLabel(found.fields);
    const key = (label: string) => f[label]?.key ?? "";
    const summary = await fill(
      found.fields,
      {
        answers: [
          answer(key("First name"), "Jordan"),
          answer(key("Email"), "jordan@example.com"),
          answer(key("Phone number"), "540-555-0134"),
          answer(key("Resume"), { kind: "resume", path: "/var/resume.pdf" }),
          answer(key("Let the company know about your interest working there"), "Hello."),
        ],
        unanswered: [],
      },
      RESUME,
      found,
    );

    expect(summary.filled).toBe(5);
    expect(heard).toEqual(["input", "change"]);
    expect(inner<HTMLInputElement>("#first-name-input", "input").value).toBe("Jordan");
    expect(inner<HTMLInputElement>("#email-input", "input").value).toBe("jordan@example.com");
    expect(inner<HTMLInputElement>("oc-phone-number", "input[type=tel]").value).toBe(
      "540-555-0134",
    );
    expect(inner<HTMLTextAreaElement>("oc-textarea", "textarea").value).toBe("Hello.");
    expect(
      inner<HTMLInputElement>("oc-resume-upload spl-dropzone", "input[type=file]").files?.[0]?.name,
    ).toBe(RESUME.name);
    expect(
      inner<HTMLInputElement>("oc-apply-with-resume spl-dropzone", "input[type=file]").files
        ?.length ?? 0,
    ).toBe(0);
    expect(
      document.querySelector<HTMLInputElement>("oc-avatar input[type=file]")?.files?.length ?? 0,
    ).toBe(0);
  });

  it("still reads nothing from loose inputs in a component with no form around them", () => {
    document.body.innerHTML = "<my-widget></my-widget>";
    const root = document.querySelector("my-widget")?.attachShadow({ mode: "open" });
    root?.append(
      Object.assign(document.createElement("input"), { type: "email" }),
      Object.assign(document.createElement("textarea")),
    );
    expect(findScope()).toBeNull();
  });

  it("reads a form whose controls are all in its components' shadow roots", () => {
    document.body.innerHTML = '<form><x-field id="name"></x-field></form>';
    const root = document.querySelector("x-field")?.attachShadow({ mode: "open" });
    if (root) root.innerHTML = '<label for="n">Full name</label><input id="n" required>';
    expect(findScope()?.localName).toBe("form");
    expect(scan().fields).toMatchObject([{ label: "Full name", kind: "text", required: true }]);
  });

  it("never attaches the resume to the Easy Apply dropzone or the profile image", async () => {
    loadShadow("smartrecruiters-oneclick");
    const found = scan();
    const f = byLabel(found.fields);
    const resume = { kind: "resume", path: "/var/resume.pdf" } as const;
    const summary = await fill(
      found.fields,
      {
        answers: [
          answer(f["Easy Apply"]?.key ?? "", resume),
          answer(f["Upload profile image"]?.key ?? "", resume),
        ],
        unanswered: [],
      },
      RESUME,
      found,
    );
    expect(summary.filled).toBe(0);
    expect(
      inner<HTMLInputElement>("oc-apply-with-resume spl-dropzone", "input[type=file]").files
        ?.length ?? 0,
    ).toBe(0);
    expect(
      document.querySelector<HTMLInputElement>("oc-avatar input[type=file]")?.files?.length ?? 0,
    ).toBe(0);
  });
});

function attach(host: Element | null | undefined, html: string) {
  if (!host) throw new Error("no host");
  host.attachShadow({ mode: "open" }).innerHTML = html;
}

// Hosts every <x-q> in the page with its own shadow root holding `inner[i]`.
function shadowed(html: string, inner: string[]) {
  document.body.innerHTML = html;
  document.querySelectorAll("x-q").forEach((host, i) => {
    host.attachShadow({ mode: "open" }).innerHTML = inner[i] ?? inner[0] ?? "";
  });
}

describe("shadow roots, edge cases", () => {
  it("keeps same-named radios in two components apart", () => {
    const question = (q: string) =>
      `<fieldset><legend>${q}</legend><label><input type=radio name=answer value=y>Yes</label>` +
      `<label><input type=radio name=answer value=n>No</label></fieldset>`;
    shadowed("<form><x-q></x-q><x-q></x-q></form>", [
      question("Authorized?"),
      question("Sponsorship?"),
    ]);
    const fields = scan().fields;
    expect(fields.map((x) => [x.label, x.options])).toEqual([
      ["Authorized?", ["Yes", "No"]],
      ["Sponsorship?", ["Yes", "No"]],
    ]);
    expect(new Set(fields.map((x) => x.key)).size).toBe(2);
  });

  it("gives two inputs at the top of one shadow root their own keys", () => {
    shadowed("<form><x-q></x-q></form>", ['<input placeholder="Start"><input placeholder="End">']);
    const keys = scan().fields.map((x) => x.key);
    expect(keys).toHaveLength(2);
    expect(new Set(keys).size).toBe(2);
  });

  it("reads a checkbox group sharing its name with a hidden box in a shadow root", () => {
    shadowed("<form><x-q></x-q></form>", [
      "<div><div class=g><label><input type=checkbox name=days value=1>Mon</label>" +
        "<label><input type=checkbox name=days value=2>Tue</label></div>" +
        "<input type=checkbox name=days hidden></div>",
    ]);
    expect(scan().fields.map((x) => x.options)).toEqual([["Mon", "Tue"]]);
  });

  it("reads a dropdown's options from a menu in an outer shadow root", () => {
    shadowed("<form><x-q></x-q></form>", [
      "<div role=listbox id=menu><div role=option>Austin</div></div><x-input></x-input>",
    ]);
    const outer = document.querySelector("x-q")?.shadowRoot;
    attach(
      outer?.querySelector("x-input"),
      "<label for=c>City</label><input id=c role=combobox aria-controls=menu>",
    );
    expect(scan().fields).toMatchObject([{ label: "City", kind: "combobox", options: ["Austin"] }]);
  });

  it("prefers a bigger application form in shadow roots over a small light-DOM form", () => {
    shadowed(
      '<form id=alerts><input type=email aria-label="Email"></form><x-apply-form></x-apply-form>',
      [],
    );
    attach(
      document.querySelector("x-apply-form"),
      "<input aria-label=A><input aria-label=B type=email><textarea aria-label=C></textarea>" +
        "<x-q></x-q>",
    );
    attach(
      document.querySelector("x-apply-form")?.shadowRoot?.querySelector("x-q"),
      "<form><input type=tel></form>",
    );
    expect(findScope()?.localName).toBe("x-apply-form");
  });

  it("reads a light-DOM page the same with an unrelated shadow root on it", () => {
    load("linkedin-easy-apply");
    const before = scan().fields;
    const icon = document.createElement("x-icon");
    icon.attachShadow({ mode: "open" }).innerHTML = "<span>i</span>";
    scan().root.append(icon);
    expect(scan().fields).toEqual(before);
  });
});

describe("light-DOM pages keep reading as before", () => {
  it("still counts a required class wrapped around the label text", () => {
    document.body.innerHTML =
      '<form><label for=a><span class="required">First name</span></label><input id=a>' +
      "<textarea></textarea></form>";
    expect(scan().fields[0]).toMatchObject({ label: "First name", required: true });
  });

  it("names a dropzone by its section only when it is the section's one file box", () => {
    document.body.innerHTML =
      "<form><h3>Resume</h3><div><label for=r>Choose a file or drop it here</label>" +
      "<input type=file id=r></div><div class=q><div class=label>Cover letter</div><div>" +
      "<label for=c>Choose a file or drop it here</label><input type=file id=c></div></div>" +
      "<input type=email aria-label=Email></form>";
    expect(scan().fields.map((x) => [x.label, x.kind])).toEqual([
      ["Choose a file or drop it here", "file"],
      ["Cover letter", "file"],
      ["Email", "email"],
    ]);
  });
});

describe("the resume guard", () => {
  it("attaches the resume to a box labelled with an accented Résumé", async () => {
    document.body.innerHTML = `<form><label for="r">Résumé</label><input id="r" type="file" accept=".pdf,.docx"></form>`;
    const found = scan();
    const key = found.fields[0]?.key ?? "";
    const summary = await fill(
      found.fields,
      { answers: [answer(key, { kind: "resume", path: "/var/resume.pdf" })], unanswered: [] },
      RESUME,
      found,
    );
    expect(summary.filled).toBe(1);
    expect(document.querySelector<HTMLInputElement>("#r")?.files?.length).toBe(1);
  });
});
