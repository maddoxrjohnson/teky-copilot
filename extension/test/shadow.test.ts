import { afterEach, describe, expect, it, vi } from "vitest";

import { byIdNear, deepAll, findScope, type Extraction } from "../src/page/extract";
import { fill, readClosedMenus } from "../src/page/fill";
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

  it("reads ARIA radios that wrap a hidden native radio once, through the ARIA radios", () => {
    document.body.innerHTML = `<form><label for="c">City</label><input id="c"><div role="radiogroup" aria-label="Willing to relocate?">
      <div role="radio" aria-checked="false">Yes<input type="radio" name="r" value="y" style="display:none"></div>
      <div role="radio" aria-checked="false">No<input type="radio" name="r" value="n" style="display:none"></div>
    </div></form>`;
    const fields = scan().fields.filter((f) => f.label === "Willing to relocate?");
    expect(fields).toHaveLength(1);
    expect(fields[0]?.kind).toBe("radio");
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

const SCREENING = "smartrecruiters-oneclick-screening";
const EDUCATION = "What is your highest level of education?";
const AUTHORIZED =
  "Are you legally authorized or have the legal right to work in the country you have selected?";
const HISPANIC = "Are you Hispanic or Latino?";
const DEGREES = ["High School", "Bachelor's Degree", "Master's Degree"];

const fieldFor = (found: Extraction, label: string) => {
  const field = found.fields.find((f) => f.label === label);
  if (!field) throw new Error(`no field ${label}`);
  return field;
};

const inputFor = (found: Extraction, label: string) =>
  found.elements.get(fieldFor(found, label).key)?.[0] as HTMLInputElement;

// The page's script, which a capture doesn't carry: a click or typing in the box fills its menu
// with rows whose role=option sits in each row's shadow root, a pressed row is chosen and the menu
// empties, and only Escape closes it otherwise.
function liveDropdown(input: HTMLInputElement, choices: string[]) {
  const menu = byIdNear(input, input.getAttribute("aria-controls") ?? "");
  if (!menu) throw new Error("no menu");
  const heard: string[] = [];
  const open = () =>
    setTimeout(() => {
      const typed = input.value.toLowerCase();
      menu.replaceChildren(
        ...choices
          .filter((c) => c.toLowerCase().includes(typed))
          .map((choice) => {
            const row = document.createElement("x-option");
            row.attachShadow({ mode: "open" }).innerHTML =
              '<div role="option" aria-selected="false"><span><slot></slot></span></div>';
            row.textContent = choice;
            const option = row.shadowRoot?.firstElementChild;
            option?.addEventListener("click", () => {
              option.setAttribute("aria-selected", "true");
              input.value = choice;
              menu.replaceChildren();
            });
            return row;
          }),
      );
      input.setAttribute("aria-expanded", "true");
    }, 30);
  input.addEventListener("click", () => {
    heard.push("click");
    open();
  });
  input.addEventListener("input", open);
  input.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    heard.push("escape");
    menu.replaceChildren();
    input.setAttribute("aria-expanded", "false");
  });
  return { menu, heard };
}

let pageScript = new AbortController();

// A radio the page marks checked when clicked, the way its own script would.
function liveRadios() {
  document.body.addEventListener(
    "click",
    (event) => {
      const radio = event
        .composedPath()
        .find((n) => n instanceof Element && n.matches("[role=radio]"));
      if (!(radio instanceof Element)) return;
      for (const other of radio.parentElement?.querySelectorAll("[role=radio]") ?? []) {
        other.setAttribute("aria-checked", String(other === radio));
      }
    },
    { signal: pageScript.signal },
  );
}

describe("SmartRecruiters' screening step", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    pageScript.abort();
    pageScript = new AbortController();
  });

  it("names each dropdown by its question, never a selector path", () => {
    loadShadow(SCREENING);
    const fields = scan().fields;
    expect(fields.filter((f) => /^body >| > /.test(f.label))).toEqual([]);
    expect(fieldFor(scan(), EDUCATION)).toMatchObject({ kind: "combobox", required: true });
    expect(fields.filter((f) => f.kind === "combobox" && f.required)).toHaveLength(8);
  });

  // Live in Chrome the slotted question text didn't come through, so the required dropdowns'
  // labels read as a bare "*" and the question on the outer component's aria-label went unused.
  it("names a dropdown from its outer component when the slotted question is missing", () => {
    loadShadow(SCREENING);
    deepAll(document, "[aria-label] > [slot=label-content]").forEach((n) => n.remove());
    const fields = scan().fields.filter((f) => f.kind === "combobox");
    expect(fields.map((f) => [f.label, f.required])).toEqual([
      ["What is your major?", false],
      [EDUCATION, true],
      ["What is your current cumulative GPA?", true],
      ["What is your expected (or actual) graduation month?", true],
      ["What is your expected graduation year?", true],
      ["Select your desired work locations in the U.S.:", true],
      ["Please select your area of interest(s):", true],
      ["Gender", true],
      ["What race do you most closely associate with?", true],
      ["Do you have (or have a history/record of having) a disability?", false],
    ]);
  });

  it("reads the open graduation-month dropdown's rows", () => {
    loadShadow(SCREENING);
    const month = fieldFor(scan(), "What is your expected (or actual) graduation month?");
    expect(month.options.slice(0, 3)).toEqual(["January", "February", "March"]);
    expect(month.options).toHaveLength(12);
  });

  it("reads the Yes/No questions drawn as ARIA radios in slots", () => {
    loadShadow(SCREENING);
    const radios = scan().fields.filter((f) => f.kind === "radio");
    expect(radios).toHaveLength(15);
    expect(radios[0]).toMatchObject({
      label: AUTHORIZED,
      options: ["Yes", "No"],
      required: false,
      current_value: null,
    });
    expect(radios[1]).toMatchObject({ required: true });
    expect(radios[1]?.label).toMatch(/^Will you now or in the future require support/);
    expect(radios.find((f) => f.label === HISPANIC)).toMatchObject({ required: true });
    expect(radios.at(-1)?.options).toEqual(["Yes", "No", "Prefer not to answer"]);
    expect(radios.filter((f) => f.required)).toHaveLength(11);
    expect(new Set(radios.map((f) => f.key)).size).toBe(15);
  });

  it("clicks the matching ARIA radio and checks it took", async () => {
    loadShadow(SCREENING);
    liveRadios();
    const found = scan();
    const key = fieldFor(found, HISPANIC).key;
    const summary = await fill(
      found.fields,
      { answers: [answer(key, "No")], unanswered: [] },
      null,
      found,
    );
    expect(summary.filled).toBe(1);
    const [yes, no] = found.elements.get(key) ?? [];
    expect(no?.getAttribute("aria-checked")).toBe("true");
    expect(yes?.getAttribute("aria-checked")).toBe("false");
  });

  it("doesn't count an ARIA radio the page didn't check", async () => {
    loadShadow(SCREENING);
    const found = scan();
    const key = fieldFor(found, HISPANIC).key;
    const summary = await fill(
      found.fields,
      { answers: [answer(key, "No")], unanswered: [] },
      null,
      found,
    );
    expect(summary.filled).toBe(0);
  });

  it("opens a dropdown whose menu is empty to read its rows, then closes it", async () => {
    loadShadow(SCREENING);
    const outside = document.createElement("input");
    document.body.append(outside);
    outside.focus();
    const found = scan();
    for (const field of found.fields.filter((f) => f.kind === "combobox" && !f.options.length)) {
      if (field.label !== EDUCATION) liveDropdown(inputFor(found, field.label), ["Other"]);
    }
    const box = liveDropdown(inputFor(found, EDUCATION), DEGREES);
    const read = await readClosedMenus(found);
    expect(fieldFor(read, EDUCATION).options).toEqual(DEGREES);
    expect(read.fields.filter((f) => f.kind === "combobox" && !f.options.length)).toEqual([]);
    expect(box.heard).toEqual(["click", "escape"]);
    expect(box.menu.children).toHaveLength(0);
    expect(document.activeElement).toBe(outside);
    // The month's menu was already open, so it keeps the rows it showed.
    expect(
      fieldFor(read, "What is your expected (or actual) graduation month?").options,
    ).toHaveLength(12);
  });

  it("never opens a dropdown on a job board", async () => {
    vi.stubGlobal("location", new URL("https://www.linkedin.com/jobs/view/1"));
    loadShadow(SCREENING);
    const found = scan();
    const box = liveDropdown(inputFor(found, EDUCATION), DEGREES);
    const read = await readClosedMenus(found);
    expect(fieldFor(read, EDUCATION).options).toEqual([]);
    expect(box.heard).toEqual([]);
  });

  it("picks a dropdown's row from a menu drawn in shadow roots", async () => {
    loadShadow(SCREENING);
    const found = scan();
    const input = inputFor(found, EDUCATION);
    liveDropdown(input, DEGREES);
    const summary = await fill(
      found.fields,
      { answers: [answer(fieldFor(found, EDUCATION).key, "Bachelor's Degree")], unanswered: [] },
      null,
      found,
    );
    expect(summary.filled).toBe(1);
    expect(input.value).toBe("Bachelor's Degree");
  });
});

// Boxes in a light-DOM form, each with `id`, a label and the menu its aria-controls names.
function boxes(count: number, { dialog = false, menuRole = "listbox" } = {}) {
  const html = Array.from(
    { length: count },
    (_, i) =>
      `<label for=c${i}>Box ${i}</label><input id=c${i} role=combobox aria-controls=m${i}>` +
      `<div id=m${i} role=${menuRole}></div>`,
  ).join("");
  const form = `<form>${html}<input type=email aria-label=Email></form>`;
  document.body.innerHTML = dialog ? `<div role=dialog aria-modal=true>${form}</div>` : form;
}

describe("reading closed dropdowns", () => {
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    pageScript.abort();
    pageScript = new AbortController();
  });

  const escapes = () => {
    const heard: string[] = [];
    document.addEventListener("keydown", (e) => heard.push(e.key), {
      signal: pageScript.signal,
    });
    return heard;
  };

  it("leaves a box alone whose aria-controls names no listbox, or nothing", async () => {
    document.body.innerHTML =
      "<form><label for=a>A</label><input id=a role=combobox>" +
      "<label for=b>B</label><input id=b role=combobox aria-controls=mb><div id=mb></div>" +
      "<input type=email aria-label=Email></form>";
    const clicks: string[] = [];
    document.addEventListener("click", (e) => clicks.push((e.target as Element).id), {
      signal: pageScript.signal,
    });
    const keys = escapes();
    const found = scan();
    expect(await readClosedMenus(found)).toEqual(found);
    expect(clicks).toEqual([]);
    expect(keys).toEqual([]);
  });

  it("reads a box in a dialog but never sends Escape there", async () => {
    boxes(1, { dialog: true });
    const keys = escapes();
    const found = scan();
    const box = liveDropdown(inputFor(found, "Box 0"), ["Red", "Blue"]);
    const read = await readClosedMenus(found);
    expect(fieldFor(read, "Box 0").options).toEqual(["Red", "Blue"]);
    expect(box.heard).toEqual(["click"]);
    expect(keys).toEqual([]);
  });

  it("opens at most 15 boxes", async () => {
    boxes(17);
    const found = scan();
    const heard = found.fields
      .filter((f) => f.kind === "combobox")
      .map((f) => liveDropdown(inputFor(found, f.label), ["Yes"]).heard);
    await readClosedMenus(found);
    expect(heard.filter((h) => h.includes("click"))).toHaveLength(15);
  });

  it("moves on when a box's rows never come", async () => {
    vi.useFakeTimers();
    boxes(2);
    const found = scan();
    const read = readClosedMenus(found);
    await vi.runAllTimersAsync();
    expect((await read).fields.filter((f) => f.options.length)).toEqual([]);
    expect(document.activeElement).toBe(document.body);
  });

  it("presses no ARIA radio on a job board", async () => {
    vi.stubGlobal("location", new URL("https://www.linkedin.com/jobs/view/1"));
    loadShadow(SCREENING);
    liveRadios();
    const found = scan();
    const key = fieldFor(found, HISPANIC).key;
    const summary = await fill(
      found.fields,
      { answers: [answer(key, "No")], unanswered: [] },
      null,
      found,
    );
    expect(summary.filled).toBe(0);
    expect((found.elements.get(key) ?? []).map((r) => r.getAttribute("aria-checked"))).toEqual([
      "false",
      "false",
    ]);
  });

  it("never presses a radio drawn inside a submit button or one that is a button", async () => {
    document.body.innerHTML =
      "<form><div role=radiogroup aria-label=Slotted><x-b><span>Pick</span>" +
      "<div role=radio aria-checked=false>Yes</div><div role=radio aria-checked=false>No</div>" +
      "</x-b></div><div role=radiogroup aria-label=Buttons>" +
      "<button type=button role=radio aria-checked=false>Yes</button>" +
      "<button type=button role=radio aria-checked=false>No</button></div>" +
      "<input type=email aria-label=Email></form>";
    attach(document.querySelector("x-b"), "<button type=submit><slot></slot></button>");
    liveRadios();
    const pressed: EventTarget[] = [];
    document.addEventListener("click", (e) => e.target && pressed.push(e.target), {
      signal: pageScript.signal,
    });
    const found = scan();
    const radios = found.fields.filter((f) => f.kind === "radio");
    expect(radios.map((f) => f.label)).toEqual(["Slotted", "Buttons"]);
    const summary = await fill(
      found.fields,
      { answers: radios.map((f) => answer(f.key, "No")), unanswered: [] },
      null,
      found,
    );
    expect(summary.filled).toBe(0);
    expect(pressed).toEqual([]);
  });
});
