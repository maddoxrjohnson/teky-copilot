import { describe, expect, it } from "vitest";

import { findScope, pageContext } from "../src/page/extract";
import type { FormField } from "../src/types";
import { load, scan } from "./load";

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
