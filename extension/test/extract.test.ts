import { describe, expect, it } from "vitest";

import { findScope, pageContext, shown } from "../src/page/extract";
import type { FormField } from "../src/types";
import { load, read, scan } from "./load";

const byLabel = (fields: FormField[]) => Object.fromEntries(fields.map((f) => [f.label, f]));
const extract = () => scan().fields;

describe("extractFields", () => {
  it("reads the LinkedIn Easy Apply step inside the dialog only", () => {
    load("linkedin-easy-apply");
    expect(findScope()?.getAttribute("role")).toBe("dialog");
    const fields = extract();
    expect(fields.map((f) => f.key)).not.toContain("#global-search");
    const f = byLabel(fields);
    expect(f["First name"]).toMatchObject({
      key: "#first-name",
      kind: "text",
      required: true,
      current_value: "Jordan",
      section: "Contact info",
    });
    expect(f["Phone country code"]).toMatchObject({
      kind: "select",
      options: ["United States (+1)", "Canada (+1)"],
      current_value: null,
    });
    expect(f["Upload resume"]).toMatchObject({ key: "#resume-upload", kind: "file" });
    expect(f["Are you legally authorized to work in the United States?"]).toMatchObject({
      key: 'input[type=radio][name="authorized"]',
      kind: "radio",
      required: true,
      options: ["Yes", "No"],
      option_keys: ["#auth-yes", "#auth-no"],
      section: "Additional questions",
    });
  });

  it("reads the Handshake modal's question containers", () => {
    load("handshake-apply-modal");
    const f = byLabel(extract());
    expect(f.Resume).toMatchObject({ key: 'input[name="resume"]', kind: "file", required: true });
    expect(f["Cover letter"]).toMatchObject({ kind: "file", required: false });
    expect(f["Which best describes your work authorization?"]).toMatchObject({
      kind: "select",
      required: true,
      options: ["U.S. citizen or permanent resident", "Require sponsorship"],
    });
    expect(f["Why are you interested in Globex?"]).toMatchObject({
      kind: "textarea",
      help_text: "A few sentences is plenty.",
    });
    expect(f["I agree to share my Handshake profile with Globex"]).toMatchObject({
      kind: "checkbox",
      options: ["I agree to share my Handshake profile with Globex"],
      current_value: [],
    });
  });

  it("reads the Indeed form, skipping hidden and honeypot inputs", () => {
    load("indeed-apply");
    const fields = extract();
    expect(fields.map((x) => x.key)).not.toContain('input[name="website_hp"]');
    expect(fields.map((x) => x.key)).not.toContain('input[name="csrf"]');
    const f = byLabel(fields);
    expect(f["City, state"]).toMatchObject({ kind: "combobox", required: true, options: [] });
    expect(f["What is the highest level of education you have completed?"]).toMatchObject({
      kind: "radio",
      options: ["High school", "Bachelor's", "Master's"],
    });
    expect(f["How many years of SQL experience do you have?"]).toMatchObject({
      kind: "text",
      required: true,
    });
    expect(f["Tell us about a project you're proud of."]).toMatchObject({
      kind: "textarea",
      required: true,
    });
    expect(f["Willing to commute?"]).toMatchObject({ kind: "radio", options: ["Yes", "No"] });
  });

  it("help text skips a react-select placeholder and reads the -description convention", () => {
    document.body.innerHTML = `<form>
      <label for="a">Team</label>
      <input id="a" role="combobox" aria-describedby="react-select-a-placeholder" />
      <div id="react-select-a-placeholder">Choose one</div>
      <div id="a-description">Pick the team you want.</div>
      <label for="b">Level</label>
      <input id="b" role="combobox" aria-describedby="react-select-b-placeholder b-note" />
      <div id="react-select-b-placeholder">Select...</div>
      <div id="b-note">Most people pick junior.</div>
      <label for="c">Name</label><input id="c" type="text" />
      <button type="submit">Submit</button></form>`;
    const f = byLabel(extract());
    expect(f.Team?.help_text).toBe("Pick the team you want.");
    expect(f.Level?.help_text).toBe("Most people pick junior.");
  });
});

describe("findScope", () => {
  const SEARCH_BAR = `
    <header><form><input role="combobox" aria-label="Search jobs" value="data engineer" /></form></header>`;

  it("reads nothing when no application form or dialog is open", () => {
    load("linkedin-easy-apply");
    document.querySelector("[role=dialog]")?.remove();
    expect(findScope()).toBeNull();
  });

  it("never treats a search bar as the form, even with the user typing in it", () => {
    document.body.innerHTML = `${SEARCH_BAR}
      <form><input type="search" name="q" /><select name="sort"><option>Newest</option></select></form>`;
    document.querySelector<HTMLInputElement>("[role=combobox]")?.focus();
    expect(findScope()).toBeNull();
  });

  it("skips the search bar for the application form beside it", () => {
    document.body.innerHTML = `${SEARCH_BAR}
      <form id="apply"><label for="n">Name</label><input id="n" /></form>`;
    document.querySelector<HTMLInputElement>("[role=combobox]")?.focus();
    expect(findScope()?.id).toBe("apply");
  });

  describe("a picker's search box inside a field", () => {
    const applyForm = (dropdownAttr: string) => `<form id="apply">
      <label for="f1">First name</label><input id="f1" />
      <label for="f2">Last name</label><input id="f2" />
      <label for="f3">Email</label><input id="f3" type="email" />
      <label for="f4">Phone</label>
      <div class="phone-picker"><input id="f4" type="tel" />
        <div class="dropdown" ${dropdownAttr}>
          <input type="search" role="combobox" aria-label="Search" placeholder="Search" aria-controls="cl" />
          <ul role="listbox" id="cl"><li role="option">Canada</li></ul>
        </div></div>
      <label for="f5">City</label><input id="f5" />
      <label for="f6">Country</label><select id="f6"><option>Canada</option><option>Mexico</option></select>
      <label for="f7">LinkedIn</label><input id="f7" type="url" />
      <label for="f8">Website</label><input id="f8" type="url" />
      <label for="f9">Why us?</label><textarea id="f9"></textarea>
      <label for="f10">Start date</label><input id="f10" type="date" />
      <label for="f11">Salary</label><input id="f11" />
      <label for="f12">Referral</label><input id="f12" />
      <div><label for="f13">Resume</label><input id="f13" type="file" /></div>
      <button type="submit">Submit</button></form>`;

    it("finds an application form whose phone picker has a search box", () => {
      for (const attr of ["hidden", ""]) {
        document.body.innerHTML = applyForm(attr);
        expect(findScope()?.id).toBe("apply");
      }
    });

    it("finds the application form when the user is typing in its phone picker's search box", () => {
      document.body.innerHTML = applyForm("");
      document.querySelector<HTMLInputElement>("input[type=search]")?.focus();
      expect(findScope()?.id).toBe("apply");
    });

    it("still skips a site search form with a button and a couple of filters", () => {
      document.body.innerHTML = `<form><input type="search" name="q" />
      <select name="loc"><option>Anywhere</option></select><select name="type"><option>Any</option></select>
      <button>Search</button></form>`;
      expect(findScope()).toBeNull();
    });

    it("skips a form whose search landmark holds several fields of its own", () => {
      document.body.innerHTML = `<form><div role="search"><input name="q" /><input name="where" />
      <select name="dept"><option>Any</option></select><select name="type"><option>Any</option></select>
      </div><button>Search</button></form>`;
      expect(findScope()).toBeNull();
    });

    it("skips a site search form with four or more filters", () => {
      document.body.innerHTML = `<form><input type="search" name="q" /><input name="where" />
      <select name="a"><option>Any</option></select><select name="b"><option>Any</option></select>
      <input type="checkbox" name="remote" /><button>Search</button></form>`;
      expect(findScope()).toBeNull();
    });

    it("skips a site search form whose search box is collapsed", () => {
      document.body.innerHTML = `<form><div style="display:none"><input type="search" name="q" /></div>
      <input name="where" /><select name="a"><option>Any</option></select>
      <select name="b"><option>Any</option></select><input type="checkbox" name="remote" />
      <button>Search</button></form>`;
      expect(findScope()).toBeNull();
    });

    it("finds a small application form whose picker's search box sits in a closed dialog", () => {
      document.body.innerHTML = `<form id="apply">
      <label for="f1">Name</label><input id="f1" />
      <label for="f2">City</label><input id="f2" />
      <label for="f3">Country</label><button aria-haspopup="dialog">Pick</button>
      <div role="dialog" hidden><input type="search" aria-label="Search" /><div role="option">Canada</div></div>
      <button type="submit">Submit</button></form>`;
      expect(findScope()?.id).toBe("apply");
    });

    it("finds a small application form whose picker's search box sits in a listbox", () => {
      document.body.innerHTML = `<form id="apply">
      <label for="f1">Name</label><input id="f1" />
      <label for="f2">City</label><input id="f2" />
      <label for="f3">Country</label><button aria-haspopup="listbox">Pick</button>
      <div role="listbox"><input type="search" aria-label="Search" /><div role="option">Canada</div></div>
      <button type="submit">Submit</button></form>`;
      expect(findScope()?.id).toBe("apply");
    });

    it.each([
      "email",
      "tel",
      "tel-national",
      "tel-local",
      "section-x tel-national",
      "section-x email",
    ])("counts a text box marked only by autocomplete=%s as an application sign", (hint) => {
      document.body.innerHTML = `<form id="apply"><input type="search" aria-label="Search" />
      <label for="n">Name</label><input id="n" />
      <label for="e">Contact</label><input id="e" type="text" autocomplete="${hint}" />
      <button type="submit">Submit</button></form>`;
      expect(findScope()?.id).toBe("apply");
    });

    it("skips an open picker dropdown inside the form that holds only a search box", () => {
      document.body.innerHTML = read(
        "../../backend/tests/fixtures/captures/greenhouse-location-city/page-1.html",
      );
      expect(shown(document.getElementById("iti-0__dropdown-content"))).toBe(true);
      expect(findScope()?.id).toBe("application-form");
      const labels = scan().fields.map((f) => f.label);
      expect(labels).toContain("Email");
      expect(labels).toContain("Phone");
    });

    it.each([`role="form"`, `class="application-form"`, `id="application-form"`])(
      "skips an open picker dropdown inside a formless application container marked %s",
      (attrs) => {
        document.body.innerHTML = `<div ${attrs}>
      <label for="n">Name</label><input id="n" /><label for="e">Email</label><input id="e" type="email" />
      <div role="dialog"><input type="search" aria-label="Search" /><div role="option">Canada</div></div></div>`;
        expect(findScope()).toBe(document.body.firstElementChild);
      },
    );

    it("scopes to an open dialog in a form that holds no fillable box", () => {
      document.body.innerHTML = `<form id="apply"><label for="n">Name</label><input id="n" /><div id="dlg" role="dialog"><input type="hidden" name="t" /><input type="submit" value="OK" /></div></form>`;
      expect(findScope()?.id).toBe("dlg");
    });

    it("scopes to an open dialog in a formless container that holds no fillable box", () => {
      document.body.innerHTML = `<div class="application-form" id="apply"><label for="n">Name</label><input id="n" /><div id="dlg" role="dialog"><input type="hidden" name="t" /><input type="submit" value="OK" /></div></div>`;
      expect(findScope()?.id).toBe("dlg");
    });

    it("still scopes to a dialog in a formless container that holds a real field beside its search box", () => {
      document.body.innerHTML = `<div class="application-form" id="apply"><label for="a">Name</label><input id="a" />
      <div id="dlg" role="dialog"><input type="search" aria-label="Search" />
      <label for="b">Nickname</label><input id="b" /></div></div>`;
      expect(findScope()?.id).toBe("dlg");
    });

    it("still scopes to a dialog in a form that holds a real field beside its search box", () => {
      document.body.innerHTML = `<form id="apply"><label for="a">Name</label><input id="a" />
      <div id="dlg" role="dialog"><input type="search" aria-label="Search" />
      <label for="b">Nickname</label><input id="b" /></div></form>`;
      expect(findScope()?.id).toBe("dlg");
    });
  });

  it("finds an application form built without a form element", () => {
    load("ashby-application");
    expect(findScope()?.className).toContain("ashby-application-form-container");
    expect(scan().fields.map((f) => f.label)).toEqual(["Name", "Email", "Location", "Resume"]);
  });

  it("leaves a search box in the open dialog out, as the backend does", () => {
    document.body.innerHTML = `<div role="dialog"><input type="search" name="q" aria-label="Search" />
      <label for="n">Name</label><input id="n" /><button>Submit</button></div>`;
    expect(scan().fields.map((f) => f.label)).toEqual(["Name"]);
  });

  it("still reads nothing from loose inputs outside any application form", () => {
    document.body.innerHTML = `<div><label for="m">Message</label><input id="m" /></div>`;
    expect(findScope()).toBeNull();
  });

  it("keeps a placeholder option that carries a value out of the options", () => {
    load("linkedin-easy-apply");
    const country = extract().find((f) => f.label === "Phone country code");
    expect(country?.options).not.toContain("Select an option");
    expect(country?.current_value).toBeNull();
  });

  describe("checkboxes that carry their own option name", () => {
    const group = (path: string, question: string, options: string[]) =>
      `<div data-field-path="${path}"><fieldset><label class="question-title" for="${path}">${question}</label>${options
        .map(
          (o, i) =>
            `<div><span><input type="checkbox" id="${path}-${i}" name="${o}" /></span><label for="${path}-${i}">${o}</label></div>`,
        )
        .join("")}</fieldset></div>`;
    const lone = `<div><input type="checkbox" id="lone" name="None" required /><label for="lone">None of the above apply to me</label></div>`;
    const page = (html: string) => {
      document.body.innerHTML = `<form>${html}</form>`;
      return byLabel(extract());
    };
    const options = ["None", "Secret", "Top Secret"];

    it("makes one question of a titled fieldset whose boxes are each named", () => {
      const f = page(group("q1", "Clearance?", options));
      expect(Object.keys(f)).toEqual(["Clearance?"]);
      expect(f["Clearance?"]).toMatchObject({
        kind: "checkbox",
        options,
        key: '[data-field-path="q1"] input[type=checkbox]',
      });
    });

    it.each([
      ["after", (g: string) => g + lone],
      ["before", (g: string) => lone + g],
    ])("keeps a lone box sharing a grouped box's name apart, %s the group", (_, order) => {
      const f = page(order(group("q1", "Clearance?", options)));
      expect(Object.keys(f).sort()).toEqual(["Clearance?", "None of the above apply to me"]);
      expect(f["Clearance?"]?.options).toEqual(options);
      expect(f["None of the above apply to me"]?.options).toEqual([
        "None of the above apply to me",
      ]);
      for (const field of Object.values(f)) {
        expect(document.querySelectorAll(field.key)).toHaveLength(field.options.length);
      }
    });

    const box = (name: string, id: string, label: string) =>
      `<div><input type="checkbox" name="${name}" id="${id}" /><label for="${id}">${label}</label></div>`;
    it.each([
      [
        "nested",
        `<fieldset><legend>Skills</legend><fieldset><legend>Front</legend>${box("s", "r", "React")}${box("s", "v", "Vue")}</fieldset><fieldset><legend>Back</legend>${box("s", "g", "Go")}${box("s", "u", "Rust")}</fieldset></fieldset>`,
      ],
      [
        "siblings",
        `<fieldset><legend>Front</legend>${box("s", "r", "React")}${box("s", "v", "Vue")}</fieldset><fieldset><legend>Back</legend>${box("s", "g", "Go")}${box("s", "u", "Rust")}</fieldset>`,
      ],
      [
        "one taken by a group",
        `<fieldset><legend>Front</legend>${box("s", "r", "React")}${box("s", "v", "Vue")}</fieldset><fieldset><legend>Back</legend>${box("s", "g", "Go")}${box("t", "u", "Rust")}</fieldset>`,
      ],
    ])("loses no option of one name across fieldsets (%s)", (_, html) => {
      document.body.innerHTML = `<form>${html}</form>`;
      const fields = extract();
      expect(fields.flatMap((f) => f.options).sort()).toEqual(["Go", "React", "Rust", "Vue"]);
      for (const field of fields) {
        expect(document.querySelectorAll(field.key)).toHaveLength(field.options.length);
      }
    });
  });
});

describe("pageContext", () => {
  it("reads only the address, posting title and company", () => {
    load("linkedin-easy-apply");
    expect(pageContext()).toEqual({
      url: location.href,
      title: "Platform Engineer",
      company: "Acme Robotics",
    });
  });
});
