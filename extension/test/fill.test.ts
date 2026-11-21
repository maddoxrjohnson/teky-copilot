import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { fill } from "../src/page/fill";
import { currentMarks, summaryText } from "../src/page/highlight";
import type { Answer, AnswerSheet, Unanswered } from "../src/types";
import { load, read, scan } from "./load";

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
const textOf = (el: Element) => currentMarks().find((m) => m.element === el)?.text;
const at = (url: string) => vi.stubGlobal("location", new URL(url));

// A React-style dropdown: typing opens its menu and narrows it, and the value only changes when
// an option is pressed, on mousedown as react-select commits. The first `deaf` presses go unheard
// and leave the menu open, the way Eightfold sometimes misses a pick. Without `owned` the input
// doesn't say which menu is its own, which opens at the end of the page. `sign` is how the page
// shows a pick took: the option marked selected, a hidden input's value, or only the menu closing.
// A `multi` menu stays open, and a second press on a picked option unpicks it.
interface ComboOptions {
  owned?: boolean;
  deaf?: number;
  tag?: "li" | "button" | "typed-button";
  sign?: "selected" | "hidden" | "none";
  chosen?: string;
  multi?: boolean;
}

function combo(id: string, label: string, choices: string[], options: ComboOptions = {}) {
  const { owned = true, deaf = 0, tag = "li", sign = "selected", multi = false } = options;
  const menuId = `${id}-menu`;
  const form =
    document.querySelector("form") ?? document.body.appendChild(document.createElement("form"));
  form.insertAdjacentHTML(
    "beforeend",
    owned
      ? `<label for="${id}">${label}</label>
         <div role="combobox" aria-controls="${menuId}" aria-expanded="false">
           <input id="${id}" aria-autocomplete="list" />
           <input type="hidden" name="${id}-value" />
           <ul id="${menuId}" role="listbox" hidden></ul>
         </div>`
      : `<label for="${id}">${label}</label><input id="${id}" role="combobox" />`,
  );
  const input = document.getElementById(id) as HTMLInputElement;
  const hidden = document.querySelector<HTMLInputElement>(`input[name="${id}-value"]`);
  const menu = owned
    ? (document.getElementById(menuId) as HTMLElement)
    : Object.assign(document.createElement("div"), { id: menuId });
  if (!owned) menu.setAttribute("role", "listbox");
  const state = {
    picked: (options.chosen ?? null) as string | null,
    presses: 0,
    events: [] as string[],
  };
  const close = () => {
    menu.hidden = true;
    menu.replaceChildren();
    if (!owned) menu.remove();
  };
  input.addEventListener("input", () => {
    const typed = input.value.toLowerCase();
    const narrowed = choices.filter((c) => c.toLowerCase().includes(typed));
    menu.replaceChildren(
      ...(narrowed.length ? narrowed : choices).map((choice) => {
        const option = document.createElement(tag === "li" ? "li" : "button");
        if (tag === "typed-button") option.setAttribute("type", "button");
        option.setAttribute("role", "option");
        option.setAttribute("aria-selected", String(state.picked === choice));
        option.textContent = choice;
        for (const type of ["pointerdown", "mousedown", "pointerup", "mouseup", "click"]) {
          option.addEventListener(type, () => state.events.push(type));
        }
        option.addEventListener("mousedown", (event) => {
          state.presses++;
          if (state.presses <= deaf || (event as MouseEvent).button !== 0) return;
          state.picked = multi && state.picked === choice ? null : choice;
          input.value = state.picked ?? "";
          if (sign === "selected") option.setAttribute("aria-selected", String(!!state.picked));
          if (sign === "hidden" && hidden) hidden.value = choice.toLowerCase();
          if (!multi) close();
        });
        return option;
      }),
    );
    menu.hidden = false;
    if (!owned) setTimeout(() => document.body.append(menu), 50);
  });
  return state;
}

let click: MockInstance<HTMLElement["click"]>;
let spies: MockInstance[] = [];
let submits = 0;
const countSubmit = () => submits++;
let pressed: EventTarget[] = [];
const countPress = (event: Event) => event.target && pressed.push(event.target);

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
  pressed = [];
  for (const type of ["pointerdown", "mousedown", "click"]) {
    document.addEventListener(type, countPress, true);
  }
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
  // Besides those, only a menu's option is ever pressed.
  for (const target of pressed) {
    const pick =
      target instanceof HTMLInputElement
        ? ["radio", "checkbox"].includes(target.type)
        : target instanceof Element && target.getAttribute("role") === "option";
    expect(pick, String(target)).toBe(true);
  }
  for (const type of ["pointerdown", "mousedown", "click"]) {
    document.removeEventListener(type, countPress, true);
  }
  vi.unstubAllGlobals();
});

describe("fill", () => {
  it("fills a LinkedIn Easy Apply step and flags what needs the user", async () => {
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
    const summary = await fill(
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

  it("fills the Handshake modal but leaves the cover letter to the user", async () => {
    load("handshake-apply-modal");
    const found = scan();
    const summary = await fill(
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

  it("types into Indeed's combobox and leaves button choices unclicked", async () => {
    at("https://www.indeed.com/apply/42");
    load("indeed-apply");
    const found = scan();
    const commute = found.fields.find((f) => f.label === "Willing to commute?");
    const summary = await fill(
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

  it("clears the previous highlights on the next fill", async () => {
    load("indeed-apply");
    const before = scan();
    await fill(before.fields, sheet([answer("#q-sql", "2")]), null, before);
    const first = currentMarks().length;
    const after = scan();
    await fill(after.fields, sheet([answer("#q-sql", "2")]), null, after);
    expect(currentMarks()).toHaveLength(first);
    expect(currentMarks().find((m) => m.element.id === "q-sql")?.text).toBe("Already filled");
    expect(document.querySelectorAll("teky-copilot")).toHaveLength(1);
  });

  it("picks a radio the way React hears it, so a controlled group keeps the answer", async () => {
    load("linkedin-easy-apply");
    // React's onChange for radios listens for clicks and puts `checked` back on every render.
    let picked: string | null = null;
    const radios = [...document.querySelectorAll<HTMLInputElement>("input[name=authorized]")];
    for (const radio of radios) radio.addEventListener("click", () => (picked = radio.value));
    const rerender = () => radios.forEach((r) => (r.checked = r.value === picked));

    const found = scan();
    await fill(
      found.fields,
      sheet([answer('input[type=radio][name="authorized"]', "Yes")]),
      null,
      found,
    );
    rerender();

    expect(picked).toBe("yes");
    expect($<HTMLInputElement>("#auth-yes").checked).toBe(true);
    expect(click).toHaveBeenCalledTimes(1);
  });

  it("writes nothing when the form re-rendered while Teky was answering", async () => {
    load("linkedin-easy-apply");
    const found = scan();
    const dialog = $<HTMLElement>("[role=dialog]");
    const fresh = dialog.cloneNode(true) as HTMLElement;
    dialog.replaceWith(fresh);

    const summary = await fill(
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

  it("ticks an unnamed checkbox group's boxes by their labels", async () => {
    load("workday-checkbox-group");
    const found = scan();
    const group = found.fields.find((f) => f.label === "Type of employment desired");
    expect(group).toBeDefined();

    const summary = await fill(
      found.fields,
      sheet([answer(group?.key ?? "", ["Temporary"])]),
      null,
      found,
    );

    expect(summary.filled).toBe(1);
    expect(
      [...document.querySelectorAll<HTMLInputElement>("input:checked")].map((i) => i.id),
    ).toEqual(["c48d2fb4e0401001eaf1cca8253a0001-efd98b124a801001fb871542cc8a0004"]);
  });

  it("keeps what the user typed or picked while Teky was answering", async () => {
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
        <label for="team">Team</label>
        <div class="ant-select-selector">
          <span class="ant-select-selection-search">
            <input id="team" role="combobox" aria-controls="team-menu" />
          </span>
          <span class="ant-select-selection-item" title="Platform">Platform</span>
        </div>
        <ul id="team-menu" role="listbox"><li role="option">Payments</li></ul>
      </form>`;
    // A pick only the open menu shows, as a selected option.
    const office = combo("office", "Office", ["Denver", "Denver Tech Center"], {
      chosen: "Denver Tech Center",
    });
    const found = scan();
    $<HTMLInputElement>("#city").value = "Roanoke";
    $<HTMLSelectElement>("#size").value = "S";
    $<HTMLInputElement>("input[value=go]").checked = true;

    const summary = await fill(
      found.fields,
      sheet([
        answer("#city", "Northfield"),
        answer("#size", "M"),
        answer('input[type=checkbox][name="lang"]', ["Python"]),
        answer("#team", "Payments"),
        answer("#office", "Denver"),
      ]),
      null,
      found,
    );

    expect(summary.filled).toBe(0);
    expect(office.presses).toBe(0);
    expect(office.picked).toBe("Denver Tech Center");
    expect($<HTMLInputElement>("#office").value).toBe("");
    expect($<HTMLInputElement>("#team").value).toBe("");
    expect($<HTMLInputElement>("#city").value).toBe("Roanoke");
    expect($<HTMLSelectElement>("#size").value).toBe("S");
    expect($<HTMLInputElement>("input[value=go]").checked).toBe(true);
    expect($<HTMLInputElement>("input[value=py]").checked).toBe(false);
    expect(click).not.toHaveBeenCalled();
    expect(currentMarks().map((m) => m.text)).toEqual([
      "Kept what's there · Teky has: Northfield",
      "Kept what's there · Teky has: M",
      "Kept what's there · Teky has: Python",
      "Kept what's there · Teky has: Payments",
      "Kept what's there · Teky has: Denver",
    ]);
  });

  it("fills a phone box that only holds its dialing code, keeping the code in front", async () => {
    // Recruitee's phone box starts at "+1"; typed over, it reads the rest as a new number.
    document.body.innerHTML = `
      <form>
        <label for="phone">Phone number</label><input id="phone" type="tel" value="+1" />
        <label for="work">Work phone</label><input id="work" type="tel" value="+1 540 555 0100" />
      </form>`;
    const found = scan();

    const summary = await fill(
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

  it("picks a dropdown's option the way a click lands, so the page keeps the answer", async () => {
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    const clearance = combo("clearance", "Clearance", ["None", "Secret", "Top Secret"]);
    const sponsor = combo("sponsor", "Need sponsorship?", ["No, I will not need it", "Yes"], {
      sign: "hidden",
    });
    const color = combo("color", "Favorite color", ["Red", "Blue"]);
    const found = scan();

    const summary = await fill(
      found.fields,
      sheet([
        answer("#clearance", "Secret"),
        answer("#sponsor", "No", "answer_bank", 0.6),
        answer("#color", "Purple"),
      ]),
      null,
      found,
    );

    expect(clearance.picked).toBe("Secret");
    expect(clearance.events).toEqual(["pointerdown", "mousedown", "pointerup", "mouseup", "click"]);
    expect(sponsor.picked).toBe("No, I will not need it");
    expect($<HTMLInputElement>("#sponsor").value).toBe("No, I will not need it");
    expect(color.picked).toBeNull();
    expect(color.presses).toBe(0);
    expect($<HTMLInputElement>("#color").value).toBe("Purple");
    expect(toneOf($("#clearance"))).toBe("ok");
    expect(toneOf($("#sponsor"))).toBe("warn");
    expect(textOf($("#color"))).toBe('profile 95% · pick "Purple" from the list');
    expect(summary).toMatchObject({ filled: 2, flagged: 2 });
  });

  it("picks again when the first pick goes unheard and the menu stays open", async () => {
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    const country = combo("country", "Country", ["Canada", "United States"], {
      owned: false,
      deaf: 1,
    });
    const found = scan();

    const summary = await fill(
      found.fields,
      sheet([answer("#country", "United States")]),
      null,
      found,
    );

    expect(country.presses).toBe(2);
    expect(country.picked).toBe("United States");
    expect(toneOf($("#country"))).toBe("ok");
    expect(summary).toMatchObject({ filled: 1, flagged: 0 });
  });

  it("flags a dropdown whose pick never takes", async () => {
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    const country = combo("country", "Country", ["Canada", "United States"], { deaf: 5 });
    const found = scan();

    const summary = await fill(found.fields, sheet([answer("#country", "Canada")]), null, found);

    expect(country.presses).toBe(2);
    expect(country.picked).toBeNull();
    expect(toneOf($("#country"))).toBe("warn");
    expect(summary).toMatchObject({ filled: 0, flagged: 1 });
  });

  it("only types into a dropdown on a job board Teky never acts on", async () => {
    at("https://www.linkedin.com/jobs/view/123/apply");
    const clearance = combo("clearance", "Clearance", ["None", "Secret"]);
    const found = scan();

    const summary = await fill(found.fields, sheet([answer("#clearance", "Secret")]), null, found);

    expect($<HTMLInputElement>("#clearance").value).toBe("Secret");
    expect(document.activeElement).toBe($("#clearance"));
    expect(clearance.presses).toBe(0);
    expect(clearance.picked).toBeNull();
    expect(textOf($("#clearance"))).toBe('profile 95% · pick "Secret" from the list');
    expect(summary).toEqual({
      filled: 0,
      flagged: 1,
      page_url: "https://www.linkedin.com/jobs/view/123/apply",
    });
  });

  it("never presses an option that is also a button, link or label", async () => {
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    // Pressed, a button inside a form would send it.
    const state = combo("state", "State", ["Virginia", "Maryland"], { tag: "button" });
    const found = scan();

    const summary = await fill(found.fields, sheet([answer("#state", "Virginia")]), null, found);

    expect(state.presses).toBe(0);
    expect(state.events).toEqual([]);
    expect(submits).toBe(0);
    expect(textOf($("#state"))).toBe('profile 95% · pick "Virginia" from the list');
    expect(summary).toMatchObject({ filled: 0, flagged: 1 });
  });

  it("asks for a look when only the menu closing says a pick took", async () => {
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    const shift = combo("shift", "Shift", ["Days", "Nights"], { sign: "none" });
    const found = scan();

    const summary = await fill(found.fields, sheet([answer("#shift", "Days")]), null, found);

    expect(shift.picked).toBe("Days");
    expect(toneOf($("#shift"))).toBe("warn");
    expect(textOf($("#shift"))).toBe("profile 95% · check this");
    expect(summary).toMatchObject({ filled: 1, flagged: 1 });
  });

  it("presses once in a menu that stays open, so the pick isn't undone", async () => {
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    const skills = combo("skills", "Skills", ["Python", "Go"], { multi: true });
    const found = scan();

    const summary = await fill(found.fields, sheet([answer("#skills", "Python")]), null, found);

    expect(skills.presses).toBe(1);
    expect(skills.picked).toBe("Python");
    expect(toneOf($("#skills"))).toBe("ok");
    expect(summary).toMatchObject({ filled: 1, flagged: 0 });
  });

  it("presses an option drawn as a button that can't send the form", async () => {
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    const state = combo("state", "State", ["Virginia", "Maryland"], { tag: "typed-button" });
    const found = scan();

    const summary = await fill(found.fields, sheet([answer("#state", "Virginia")]), null, found);

    expect(state.picked).toBe("Virginia");
    expect(submits).toBe(0);
    expect(summary).toMatchObject({ filled: 1, flagged: 0 });
  });

  it("picks from Eightfold's own dropdowns", async () => {
    // Markup from Lockheed Martin's application form: each menu is drawn beside the input once
    // it's typed into, every choice a type=button. A click marks the choice, puts it in the
    // input and closes the menu.
    const real = JSON.parse(read("fixtures/eightfold-dropdowns.json")) as Record<
      string,
      { closed: string; menu: string }
    >;
    at("https://lockheedmartin.eightfold.ai/careers/apply?pid=1");
    document.body.innerHTML = `<form>${Object.values(real)
      .map((q) => q.closed)
      .join("")}</form>`;
    const inputs: Record<string, HTMLInputElement> = {};
    for (const [name, { menu }] of Object.entries(real)) {
      const input = $<HTMLInputElement>(
        `input[aria-labelledby="Application_Questions_q_${name}_label"]`,
      );
      inputs[name] = input;
      const host = input.closest("[class*=select-dropdown-main-wrapper]") as HTMLElement;
      let open: Element | null = null;
      input.addEventListener("input", () => {
        if (open) return;
        host.insertAdjacentHTML("beforeend", menu);
        open = host.lastElementChild;
        input.setAttribute("aria-expanded", "true");
        open?.addEventListener("click", (event) => {
          const option = (event.target as Element).closest("[role=option]");
          if (!option) return;
          option.setAttribute("aria-selected", "true");
          input.value = option.getAttribute("title") ?? "";
          setTimeout(() => {
            open?.remove();
            open = null;
            input.setAttribute("aria-expanded", "false");
          }, 50);
        });
      });
    }
    const found = scan();
    const key = (name: string) =>
      found.fields.find((f) => f.key === `#${inputs[name]?.id}`)?.key ?? "";

    const summary = await fill(
      found.fields,
      sheet([
        answer(key("cust16yearsage"), "Yes"),
        answer(key("veteranStatus"), "I identify as one or more"),
        answer(key("race"), "I do not wish to self-identify"),
        answer(key("customWorkAuth"), "No"),
      ]),
      null,
      found,
    );

    expect(inputs.cust16yearsage?.value).toBe("Yes");
    expect(inputs.veteranStatus?.value).toBe(
      "I identify as one or more of the Classifications of Protected Veteran Listed above",
    );
    expect(inputs.race?.value).toBe("I do not wish to self-identify");
    expect(inputs.customWorkAuth?.value).toBe("No");
    expect(currentMarks().map((m) => m.text)).toEqual(Array(4).fill("profile 95%"));
    expect(summary).toMatchObject({ filled: 4, flagged: 0 });
  });
});
