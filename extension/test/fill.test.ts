import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { fill } from "../src/page/fill";
import { currentMarks, summaryText } from "../src/page/highlight";
import type { Answer, AnswerSheet, Unanswered } from "../src/types";
import { load, scan } from "./load";

const RESUME = { name: "Jordan Rivera Resume.pdf", base64: btoa("%PDF-1.7 synthetic") };

const answer = (
  field_key: string,
  value: Answer["value"],
  source: Answer["source"] = "profile",
  confidence = 0.95,
): Answer => ({ field_key, value, source, confidence, rationale: "" });

const sheet = (answers: Answer[], unanswered: Unanswered[] = []): AnswerSheet => ({
  answers,
  unanswered,
});

const $ = <T extends Element>(selector: string) => document.querySelector(selector) as T;
const toneOf = (el: Element) => currentMarks().find((m) => m.element === el)?.tone;

let click: MockInstance<HTMLElement["click"]>;
let spies: MockInstance[] = [];
let submits = 0;
const countSubmit = () => submits++;

beforeEach(() => {
  Element.prototype.scrollIntoView ??= () => {};
  click = vi.spyOn(HTMLElement.prototype, "click");
  spies = [
    vi.spyOn(HTMLFormElement.prototype, "submit").mockImplementation(() => {}),
    vi.spyOn(HTMLFormElement.prototype, "requestSubmit").mockImplementation(() => {}),
    vi.spyOn(Element.prototype, "scrollIntoView"),
    vi.spyOn(window, "scrollTo").mockImplementation(() => {}),
  ];
  submits = 0;
  document.addEventListener("submit", countSubmit, true);
});

afterEach(() => {
  // Picking a radio or checkbox is the only click Teky makes; never a button or link.
  for (const target of click.mock.contexts) {
    expect(target).toBeInstanceOf(HTMLInputElement);
    expect(["radio", "checkbox"]).toContain((target as HTMLInputElement).type);
  }
  click.mockRestore();
  for (const spy of spies) {
    expect(spy, spy.getMockName()).not.toHaveBeenCalled();
    spy.mockRestore();
  }
  expect(submits).toBe(0);
  document.removeEventListener("submit", countSubmit, true);
});

describe("fill", () => {
  it("fills a LinkedIn Easy Apply step and flags what needs the user", () => {
    load("linkedin-easy-apply");
    const phone = $<HTMLInputElement>("#phone");
    const events: string[] = [];
    phone.addEventListener("input", () => events.push("input"));
    phone.addEventListener("change", () => events.push("change"));
    // React keeps its own tracker on the instance; only the prototype setter gets past it.
    let tracked: string | undefined;
    const native = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value");
    Object.defineProperty(phone, "value", {
      configurable: true,
      get: () => native?.get?.call(phone) as string,
      set: (v: string) => (tracked = v),
    });

    const found = scan();
    const summary = fill(
      found.fields,
      sheet(
        [
          answer("#first-name", "Jordan"),
          answer("#phone-country", "United States (+1)"),
          answer("#phone", "540-555-0134"),
          answer("#resume-upload", { kind: "resume", path: "/var/resume.pdf" }, "resume"),
          answer('input[type=radio][name="authorized"]', "Yes"),
          answer("#years-python", "3", "llm", 0.6),
          answer("#global-search", "should never be typed"),
        ],
        [{ field_key: "#clearance", reason: "not in your profile" }],
      ),
      RESUME,
      found,
    );

    expect(summary).toEqual({ filled: 5, flagged: 2, page_url: location.href });
    expect(summaryText()).toBe(
      "Teky filled 5 fields, 2 need a look — review then submit yourself.",
    );
    expect($<HTMLInputElement>("#first-name").value).toBe("Jordan");
    expect($<HTMLSelectElement>("#phone-country").value).toBe("us");
    expect(phone.value).toBe("540-555-0134");
    expect(tracked).toBeUndefined();
    expect(events).toEqual(["input", "change"]);
    expect($<HTMLInputElement>("#resume-upload").files?.[0]?.name).toBe(RESUME.name);
    expect($<HTMLInputElement>("#auth-yes").checked).toBe(true);
    expect($<HTMLInputElement>("#auth-no").checked).toBe(false);
    expect($<HTMLInputElement>("#years-python").value).toBe("3");
    expect($<HTMLInputElement>("#global-search").value).toBe("");

    expect(toneOf($("#phone"))).toBe("ok");
    expect(toneOf($(".upload"))).toBe("ok");
    expect(toneOf($("fieldset"))).toBe("ok");
    expect(toneOf($("#years-python"))).toBe("warn");
    expect(toneOf($("#clearance"))).toBe("missing");
    expect(currentMarks().find((m) => m.tone === "missing")?.text).toBe(
      "Needs you: not in your profile",
    );
    expect($<HTMLElement>("#clearance").style.outline).toContain("solid");
  });

  it("fills the Handshake modal but leaves the cover letter to the user", () => {
    load("handshake-apply-modal");
    const found = scan();
    const summary = fill(
      found.fields,
      sheet([
        answer('input[name="resume"]', { kind: "resume", path: "r.pdf" }, "resume"),
        answer('input[name="cover_letter"]', { kind: "cover_letter", path: "c.pdf" }, "resume"),
        answer('select[name="work_auth"]', "U.S. citizen or permanent resident"),
        answer('textarea[name="why_globex"]', "I like the robots.", "llm", 0.6),
        answer('input[type=checkbox][name="share_profile"]', [
          "I agree to share my Handshake profile with Globex",
        ]),
      ]),
      RESUME,
      found,
    );

    expect(summary.filled).toBe(4);
    expect(summary.flagged).toBe(2);
    expect($<HTMLInputElement>('input[name="resume"]').files?.[0]?.name).toBe(RESUME.name);
    expect($<HTMLInputElement>('input[name="cover_letter"]').files).toHaveLength(0);
    expect($<HTMLSelectElement>('select[name="work_auth"]').value).toBe("1");
    expect($<HTMLTextAreaElement>("textarea").value).toBe("I like the robots.");
    expect(toneOf($("textarea"))).toBe("warn");
    expect($<HTMLInputElement>('input[name="share_profile"]').checked).toBe(true);
  });

  it("types into Indeed's combobox and leaves button choices unclicked", () => {
    load("indeed-apply");
    const found = scan();
    const commute = found.fields.find((f) => f.label === "Willing to commute?");
    const summary = fill(
      found.fields,
      sheet([
        answer("#q-city", "Columbus, OH"),
        answer('input[type=radio][name="degree"]', "Bachelor's"),
        answer("#q-sql", "2", "answer_bank", 0.9),
        answer("#q-why", "Built a job-search tool.", "llm", 0.6),
        answer(commute?.key ?? "", "Yes"),
      ]),
      null,
      found,
    );

    expect($<HTMLInputElement>("#q-city").value).toBe("Columbus, OH");
    // Left focused, so the suggestions stay open and the typeahead doesn't wipe the text.
    expect(document.activeElement).toBe($("#q-city"));
    expect(toneOf($("#q-city"))).toBe("warn");
    expect($<HTMLInputElement>('input[name="degree"][value="1"]').checked).toBe(true);
    expect($<HTMLInputElement>("#q-sql").value).toBe("2");
    expect(currentMarks().find((m) => m.text.startsWith('Pick "Yes"'))?.tone).toBe("warn");
    // The city isn't filled until the user picks it from the list.
    expect(summary).toMatchObject({ filled: 3, flagged: 3 });
  });

  it("clears the previous highlights on the next fill", () => {
    load("indeed-apply");
    const before = scan();
    fill(before.fields, sheet([answer("#q-sql", "2")]), null, before);
    const first = currentMarks().length;
    const after = scan();
    fill(after.fields, sheet([answer("#q-sql", "2")]), null, after);
    expect(currentMarks()).toHaveLength(first);
    expect(currentMarks().find((m) => m.element.id === "q-sql")?.text).toBe("Already filled");
    expect(document.querySelectorAll("teky-copilot")).toHaveLength(1);
  });

  it("picks a radio the way React hears it, so a controlled group keeps the answer", () => {
    load("linkedin-easy-apply");
    // React's onChange for radios listens for clicks and puts `checked` back on every render.
    let picked: string | null = null;
    const radios = [...document.querySelectorAll<HTMLInputElement>("input[name=authorized]")];
    for (const radio of radios) radio.addEventListener("click", () => (picked = radio.value));
    const rerender = () => radios.forEach((r) => (r.checked = r.value === picked));

    const found = scan();
    fill(found.fields, sheet([answer('input[type=radio][name="authorized"]', "Yes")]), null, found);
    rerender();

    expect(picked).toBe("yes");
    expect($<HTMLInputElement>("#auth-yes").checked).toBe(true);
    expect(click).toHaveBeenCalledTimes(1);
  });

  it("writes nothing when the form re-rendered while Teky was answering", () => {
    load("linkedin-easy-apply");
    const found = scan();
    const dialog = $<HTMLElement>("[role=dialog]");
    const fresh = dialog.cloneNode(true) as HTMLElement;
    dialog.replaceWith(fresh);

    const summary = fill(
      found.fields,
      sheet([answer("#phone", "540-555-0134"), answer("#years-python", "3")]),
      null,
      found,
    );

    expect(summary.filled).toBe(0);
    expect($<HTMLInputElement>("#phone").value).toBe("");
    expect($<HTMLInputElement>("#years-python").value).toBe("");
    expect($<HTMLInputElement>("#global-search").value).toBe("");
  });

  it("keeps what the user typed or picked while Teky was answering", () => {
    document.body.innerHTML = `
      <form>
        <label for="city">City</label><input id="city" />
        <label for="size">Shirt size</label>
        <select id="size"><option value="">Select</option><option>S</option><option>M</option></select>
        <fieldset>
          <legend>Languages</legend>
          <label><input type="checkbox" name="lang" value="py" /> Python</label>
          <label><input type="checkbox" name="lang" value="go" /> Go</label>
        </fieldset>
      </form>`;
    const found = scan();
    $<HTMLInputElement>("#city").value = "Roanoke";
    $<HTMLSelectElement>("#size").value = "S";
    $<HTMLInputElement>("input[value=go]").checked = true;

    const summary = fill(
      found.fields,
      sheet([
        answer("#city", "Northfield"),
        answer("#size", "M"),
        answer('input[type=checkbox][name="lang"]', ["Python"]),
      ]),
      null,
      found,
    );

    expect(summary.filled).toBe(0);
    expect($<HTMLInputElement>("#city").value).toBe("Roanoke");
    expect($<HTMLSelectElement>("#size").value).toBe("S");
    expect($<HTMLInputElement>("input[value=go]").checked).toBe(true);
    expect($<HTMLInputElement>("input[value=py]").checked).toBe(false);
    expect(click).not.toHaveBeenCalled();
    expect(currentMarks().map((m) => m.text)).toEqual([
      "Kept what's there · Teky has: Northfield",
      "Kept what's there · Teky has: M",
      "Kept what's there · Teky has: Python",
    ]);
  });

  it("fills a phone box that only holds its dialing code, keeping the code in front", () => {
    // Recruitee's phone box starts at "+1"; typed over, it reads the rest as a new number.
    document.body.innerHTML = `
      <form>
        <label for="phone">Phone number</label><input id="phone" type="tel" value="+1" />
        <label for="work">Work phone</label><input id="work" type="tel" value="+1 540 555 0100" />
      </form>`;
    const found = scan();

    const summary = fill(
      found.fields,
      sheet([answer("#phone", "(540) 555-0187"), answer("#work", "(540) 555-0187")]),
      null,
      found,
    );

    expect(summary.filled).toBe(1);
    expect($<HTMLInputElement>("#phone").value).toBe("+1 (540) 555-0187");
    // A whole number already there is the user's.
    expect($<HTMLInputElement>("#work").value).toBe("+1 540 555 0100");
  });
});
