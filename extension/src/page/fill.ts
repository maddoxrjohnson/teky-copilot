import type { Answer, AnswerSheet, FileRef, FillSummary, FormField, Resume } from "../types";
import {
  CONTROLS,
  DIALOGS,
  PLACEHOLDER,
  around,
  clean,
  cleanValue,
  currentValue,
  optionLabel,
  byIdNear,
  choiceText,
  menuRows,
  rowText,
  shown,
  within,
  type Extraction,
} from "./extract";
import { clearHighlights, mark, summarize, type Tone } from "./highlight";
import { isPlatform } from "./listing";

const REVIEW_BELOW = 0.75;
// How long a dropdown's menu gets to show its choices after typing, and to close after a pick.
const MENU_MS = 1500;
const PICKED_MS = 750;
const POLL_MS = 100;
// How long a closed dropdown gets to show its rows when opened only to read them, and how many
// get opened.
const ROWS_MS = 1000;
const MAX_OPENED = 15;

type TextControl = HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement;

const isFileRef = (value: Answer["value"]): value is FileRef =>
  typeof value === "object" && !Array.isArray(value);

const asText = (value: Answer["value"]) =>
  isFileRef(value) ? "" : Array.isArray(value) ? value.join(", ") : value;

const hasValue = (value: FormField["current_value"]) =>
  Array.isArray(value) ? value.length > 0 : !!value;

const sameValue = (current: FormField["current_value"], wanted: Answer["value"]) => {
  if (isFileRef(wanted)) return false;
  const a = (Array.isArray(current) ? current : [current ?? ""]).map(clean).sort();
  const b = (Array.isArray(wanted) ? wanted : [wanted]).map(clean).sort();
  return a.join("\n").toLowerCase() === b.join("\n").toLowerCase();
};

// The same calls a keystroke-driven edit ends in, so framework-managed inputs see the change:
// React and friends shadow `value` on the instance, so the prototype's setter is the real one.
// Composed like a keystroke's, so a page listening outside a web component's shadow root hears it.
function setValue(el: TextControl, value: string, { blur = true } = {}) {
  const proto = Object.getPrototypeOf(el) as object;
  el.focus({ preventScroll: true });
  Object.getOwnPropertyDescriptor(proto, "value")?.set?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
  el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
  if (blur) el.blur();
}

// React only hears a radio or checkbox change through a click, which is also how a person picks
// one. This is the one click Teky makes, and only ever on an option input, never a button.
function setChecked(input: HTMLInputElement, checked: boolean) {
  if (input.type !== "radio" && input.type !== "checkbox") return;
  if (input.checked === checked) return;
  input.focus({ preventScroll: true });
  input.click();
  input.blur();
}

// A person's click on a menu's choice, in the order a browser sends it: many menus commit on
// mousedown and never wait for the click. Besides setChecked, pressRadio and openMenu, this is the
// one press Teky makes, and only ever on an option, never a button.
function pressOption(option: Element): boolean {
  // A click also does what the element, or one around it, does by default: a button sends its
  // form, a link opens, a label clicks its control. Eightfold draws every choice as a
  // type=button, which does nothing of the kind.
  if (
    option.getAttribute("role") !== "option" ||
    (option instanceof HTMLButtonElement
      ? option.type !== "button"
      : option.matches("a[href], input, label, select, summary")) ||
    around(option, "button, a[href], input, label, select, summary")
  ) {
    return false;
  }
  const mouse = {
    bubbles: true,
    cancelable: true,
    composed: true,
    button: 0,
    detail: 1,
  };
  const pointer = { ...mouse, pointerId: 1, pointerType: "mouse", isPrimary: true };
  option.dispatchEvent(new PointerEvent("pointerdown", { ...pointer, buttons: 1 }));
  option.dispatchEvent(new MouseEvent("mousedown", { ...mouse, buttons: 1 }));
  option.dispatchEvent(new PointerEvent("pointerup", pointer));
  option.dispatchEvent(new MouseEvent("mouseup", mouse));
  option.dispatchEvent(new MouseEvent("click", mouse));
  return true;
}

// The same click, for pressRadio and openMenu only.
function clickLike(el: Element) {
  const mouse = {
    bubbles: true,
    cancelable: true,
    composed: true,
    button: 0,
    detail: 1,
  };
  const pointer = { ...mouse, pointerId: 1, pointerType: "mouse", isPrimary: true };
  el.dispatchEvent(new PointerEvent("pointerdown", { ...pointer, buttons: 1 }));
  el.dispatchEvent(new MouseEvent("mousedown", { ...mouse, buttons: 1 }));
  el.dispatchEvent(new PointerEvent("pointerup", pointer));
  el.dispatchEvent(new MouseEvent("mouseup", mouse));
  el.dispatchEvent(new MouseEvent("click", mouse));
}

// An ARIA radio drawn as a plain element takes the same press as a menu's choice; never a button
// or anything else a click does more to.
function pressRadio(radio: Element): boolean {
  if (
    radio.getAttribute("role") !== "radio" ||
    radio.matches("button, a[href], input, label, select, summary") ||
    around(radio, "button, a[href], input, label, select, summary")
  ) {
    return false;
  }
  clickLike(radio);
  return true;
}

// Opens a dropdown the way a person's click on its box does. Only ever a text box, where a click
// does nothing else.
function openMenu(input: HTMLInputElement): boolean {
  if (
    !["text", "search"].includes(input.type) ||
    around(input, "button, a[href], label, summary")
  ) {
    return false;
  }
  input.focus({ preventScroll: true });
  clickLike(input);
  return true;
}

// Escape, which closes a menu that stays open when its box loses focus.
function closeMenu(input: HTMLInputElement) {
  input.focus({ preventScroll: true });
  for (const type of ["keydown", "keyup"]) {
    const key = { key: "Escape", bubbles: true, cancelable: true, composed: true };
    input.dispatchEvent(new KeyboardEvent(type, key));
  }
  input.blur();
}

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

async function until<T>(read: () => T | null | undefined | false, ms: number): Promise<T | null> {
  const end = Date.now() + ms;
  for (;;) {
    const found = read();
    if (found) return found;
    if (Date.now() >= end) return null;
    await wait(POLL_MS);
  }
}

const LISTBOX = "[role=listbox]";

function ownMenu(input: HTMLInputElement): Element | null {
  for (const owner of new Set([input, input.closest("[role=combobox]")])) {
    const ids = owner?.getAttribute("aria-controls") || owner?.getAttribute("aria-owns") || "";
    for (const id of ids.split(/\s+/).filter(Boolean)) {
      const menu = byIdNear(input, id);
      if (menu) return menu;
    }
  }
  return null;
}

// The menu the input points at, else one that opened with the typing; a menu drawn in a portal
// sits last on the page.
function menuFor(input: HTMLInputElement, before: Set<Element>): Element | null {
  return (
    ownMenu(input) ??
    [...document.querySelectorAll(LISTBOX)].filter((m) => shown(m) && !before.has(m)).at(-1) ??
    null
  );
}

const choicesIn = (menu: Element | null) =>
  menu && shown(menu)
    ? menuRows(menu).filter((o) => o.getAttribute("role") === "option" && shown(o))
    : [];

const words = (s: string | null) =>
  (s ?? "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim()
    .split(" ")
    .filter(Boolean);

function matching(options: Element[], wanted: string): Element | null {
  const exact = options.find((o) => rowText(o).toLowerCase() === wanted.toLowerCase());
  if (exact) return exact;
  const start = words(wanted);
  const hits = options.filter((o) => {
    const said = words(rowText(o));
    return start.length > 0 && start.every((w, i) => said[i] === w);
  });
  // "No" starts both "No, I won't need sponsorship" and "No, but I will later".
  return hits.length === 1 ? (hits[0] ?? null) : null;
}

const selected = (option: Element) => option.getAttribute("aria-selected") === "true";

// Where a dropdown draws what's chosen: its combobox wrapper, else the control around the input,
// as react-select's control or Ant Design's selector.
const boxOf = (input: HTMLInputElement) => {
  const owner = input.closest("[role=combobox]");
  if (owner && owner !== input) return owner;
  return (
    input.closest("[class*=control], [class*=Control], [class*=selector]") ?? input.parentElement
  );
};

const NOT_CHOSEN = [
  CONTROLS,
  "[role=listbox], [role=option], label, [class*=placeholder], [class*=Placeholder]",
  "[role=alert], [role=status], [aria-live], svg, script, style",
].join(", ");

// The choice a dropdown shows beside its input, which the input's own value doesn't hold:
// everything else in its box but the label, placeholder, help and error text.
function chosenText(input: HTMLInputElement): string {
  const box = boxOf(input);
  if (!box) return "";
  const notes = ["aria-labelledby", "aria-describedby", "aria-errormessage"]
    .flatMap((a) => (input.getAttribute(a) ?? "").split(/\s+/))
    .map((id) => (id ? byIdNear(input, id) : null));
  const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT);
  const parts: string[] = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const parent = node.parentElement;
    if (!parent || parent.closest(NOT_CHOSEN) || !shown(parent)) continue;
    if (notes.some((n) => n?.contains(parent))) continue;
    parts.push(node.textContent ?? "");
  }
  const text = clean(parts.join(" "));
  return PLACEHOLDER.test(text) || text === clean(input.placeholder) ? "" : text;
}

// What says a press was heard, since the typed text alone already reads the same as the option:
// a choice shown beside the input, a hidden value that changed, or an error that cleared.
function commitSigns(input: HTMLInputElement) {
  const box = boxOf(input);
  const stores = [
    ...(box?.parentElement ?? input).querySelectorAll<HTMLInputElement | HTMLSelectElement>(
      "input[type=hidden], select",
    ),
  ];
  const values = stores.map((s) => s.value);
  const invalid = [input, input.closest("[role=combobox]")].filter(
    (el): el is Element => el?.getAttribute("aria-invalid") === "true",
  );
  return (text: string) =>
    stores.some((s, i) => s.value && s.value !== values[i]) ||
    invalid.some((el) => el.getAttribute("aria-invalid") !== "true") ||
    chosenText(input).toLowerCase().includes(text.toLowerCase());
}

const shows = (input: HTMLInputElement, text: string) => {
  const now = currentValue("combobox", [input]);
  return (Array.isArray(now) ? now : [now ?? ""]).some(
    (v) => clean(v).toLowerCase() === text.toLowerCase(),
  );
};

// "unsure" when only the menu closing says the pick took.
type Picked = "taken" | "unsure" | "kept" | "missed";

// Types the answer, then picks it from the menu so the page commits it.
async function pick(input: HTMLInputElement, wanted: string): Promise<Picked> {
  if (chosenText(input)) return "kept";
  const before = new Set([...document.querySelectorAll(LISTBOX)].filter(shown));
  const typedOver = input.value;
  setValue(input, wanted, { blur: false });
  const open = () => {
    const menu = menuFor(input, before);
    return choicesIn(menu).length ? menu : null;
  };
  // Eightfold sometimes doesn't hear the first pick after a text box and leaves its menu open.
  for (let tries = 0; tries < 2; tries++) {
    const choices = choicesIn(await until(open, MENU_MS));
    if (tries === 0 && choices.some(selected)) {
      setValue(input, typedOver, { blur: false });
      return "kept";
    }
    const option = matching(choices, clean(wanted));
    if (!option) return "missed";
    // A multi-select keeps its menu open, and a second press on a picked option unpicks it.
    if (selected(option)) return "taken";
    const text = rowText(option);
    const signs = commitSigns(input);
    const took = () => selected(option) || signs(text);
    if (!pressOption(option)) return "missed";
    if (await until(() => took() || !open(), PICKED_MS)) {
      if (await until(took, POLL_MS * 3)) return "taken";
      if (!open()) return shows(input, text) ? "unsure" : "missed";
    }
  }
  return "missed";
}

// The resume only goes to a box that asks for one, the way the backend's own rule reads its label,
// and that takes a PDF: never to a profile photo or an "Easy Apply" box. \b fails next to é
// without the u flag, so the edges are spelled out.
const RESUME_BOX = /(?<![a-z])(?:r[eé]sum[eé]|cv|curriculum vitae)(?![a-z])/i;
const takesPdf = (input: HTMLInputElement) => {
  const types = input.accept.split(",").map((t) => t.trim().toLowerCase());
  return (
    !input.accept.trim() ||
    types.some((t) => [".pdf", "application/pdf", "application/*", "*/*"].includes(t))
  );
};

function attach(input: HTMLInputElement, resume: Resume) {
  const bytes = Uint8Array.from(atob(resume.base64), (c) => c.charCodeAt(0));
  const transfer = new DataTransfer();
  transfer.items.add(new File([bytes], resume.name, { type: "application/pdf" }));
  input.files = transfer.files;
  input.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
  input.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
}

// The element whose outline says "this question": the group's box for a set of options, the
// visible wrapper for a hidden file input.
function outlineTarget(elements: Element[], field: FormField): HTMLElement | null {
  const first = elements[0];
  if (!(first instanceof HTMLElement)) return null;
  if (field.kind === "file") return first.parentElement ?? first;
  if (elements.length > 1 || field.kind === "radio" || field.kind === "checkbox") {
    const group = first.closest<HTMLElement>("fieldset, [role=radiogroup], [role=group]");
    if (group) return group;
    let node = first.parentElement;
    while (node && !elements.every((e) => node?.contains(e))) node = node.parentElement;
    return node ?? first;
  }
  return first;
}

// Recruitee's phone box starts out holding the country's dialing code ("+1"); that alone is
// still an empty box, not something the user typed.
const DIAL_CODE = /^\+\d{1,4}$/;

function onlyDialCode(field: FormField, now: FormField["current_value"]): string | null {
  const shown = typeof now === "string" ? now.trim() : "";
  return field.kind === "tel" && DIAL_CODE.test(shown) ? shown : null;
}

const SOURCE_NAMES: Record<Answer["source"], string> = {
  profile: "profile",
  resume: "resume",
  answer_bank: "answer bank",
  llm: "AI draft",
  default: "default",
  human: "you",
};

interface Outcome {
  tone: Tone;
  text: string;
  filled: boolean;
}

async function apply(
  field: FormField,
  elements: Element[],
  now: FormField["current_value"],
  answer: Answer,
  resume: Resume | null,
  picks: boolean,
): Promise<Outcome> {
  const first = elements[0];
  const pct = `${Math.round(answer.confidence * 100)}%`;
  const essay = answer.source === "llm" && field.kind === "textarea";
  const shaky = answer.confidence < REVIEW_BELOW || essay;
  const credit = `${SOURCE_NAMES[answer.source]} ${pct}`;
  const done = (): Outcome => ({
    tone: shaky ? "warn" : "ok",
    text: shaky ? `${credit} · check this` : credit,
    filled: true,
  });
  const skip = (text: string): Outcome => ({ tone: "warn", text, filled: false });

  if (!first) return skip("Couldn't find this field");
  const dialCode = onlyDialCode(field, now);
  if (hasValue(now) && !dialCode) {
    return sameValue(now, answer.value)
      ? { tone: "ok", text: "Already filled", filled: false }
      : skip(`Kept what's there · Teky has: ${asText(answer.value) || "a file"}`);
  }

  switch (field.kind) {
    case "file": {
      if (!(first instanceof HTMLInputElement)) return skip("Attach this yourself");
      if (!isFileRef(answer.value) || answer.value.kind !== "resume" || !resume) {
        return skip("Attach this yourself");
      }
      if (!RESUME_BOX.test(field.label) || !takesPdf(first)) return skip("Attach this yourself");
      attach(first, resume);
      return done();
    }
    case "select": {
      if (!(first instanceof HTMLSelectElement)) return skip("Pick this yourself");
      const wanted = clean(asText(answer.value));
      const option = [...first.options].find((o) => clean(o.textContent) === wanted);
      if (!option) return skip(`Pick "${wanted}" yourself`);
      setValue(first, option.value);
      return done();
    }
    case "radio":
    case "checkbox": {
      const inputs = elements.filter((e): e is HTMLInputElement => e instanceof HTMLInputElement);
      if (!inputs.length && picks && field.kind === "radio" && typeof answer.value === "string") {
        const wanted = clean(answer.value).toLowerCase();
        const radio = elements.find((e) => clean(choiceText(e)).toLowerCase() === wanted);
        const checked = () => radio?.getAttribute("aria-checked") === "true";
        if (radio && pressRadio(radio) && (await until(checked, PICKED_MS))) return done();
      }
      // Choices drawn as buttons only change on a click, and clicking those is the user's job.
      if (!inputs.length) return skip(`Pick "${asText(answer.value)}" yourself`);
      const wanted = (Array.isArray(answer.value) ? answer.value : [asText(answer.value)]).map(
        clean,
      );
      const hits = inputs.filter((i) => wanted.includes(clean(optionLabel(i))));
      if (hits.length !== wanted.length) return skip(`Pick "${wanted.join(", ")}" yourself`);
      // Only ever ticks: a box that's already ticked is the user's, not Teky's to clear.
      hits.forEach((i) => setChecked(i, true));
      return done();
    }
    case "combobox": {
      if (!(first instanceof HTMLInputElement)) return skip("Pick this yourself");
      const wanted = asText(answer.value);
      if (picks && wanted) {
        const picked = await pick(first, wanted);
        if (picked === "taken") return done();
        if (picked === "unsure")
          return { tone: "warn", text: `${credit} · check this`, filled: true };
        if (picked === "kept") return skip(`Kept what's there · Teky has: ${wanted}`);
      }
      // Typing narrows the list, and most typeaheads drop the text on blur, so focus stays put
      // and choosing the entry is left to the user. Until they do, nothing is filled.
      if (!picks) setValue(first, wanted, { blur: false });
      return skip(`${credit} · pick "${wanted}" from the list`);
    }
    default: {
      if (!(first instanceof HTMLInputElement || first instanceof HTMLTextAreaElement)) {
        return skip("Fill this yourself");
      }
      const text = asText(answer.value);
      // The code stays in front: typed over, the box reads the rest as a new international number.
      setValue(first, dialCode && !text.trimStart().startsWith("+") ? `${dialCode} ${text}` : text);
      return done();
    }
  }
}

// The element that has focus, inside shadow roots too.
function focused(): Element | null {
  let el = document.activeElement;
  while (el?.shadowRoot?.activeElement) el = el.shadowRoot.activeElement;
  return el;
}

// Some dropdowns only draw their rows once opened, which leaves the answers nothing to choose
// from. Each one whose menu is there but empty is opened the way a person would, read and closed
// again, one at a time. Never on a job board, where Teky only types.
export async function readClosedMenus(scan: Extraction): Promise<Extraction> {
  if (isPlatform(location.href)) return scan;
  const back = focused();
  let opened = 0;
  const fields: FormField[] = [];
  for (const field of scan.fields) {
    const input = scan.elements.get(field.key)?.[0];
    const menu =
      field.kind === "combobox" &&
      !field.options.length &&
      !hasValue(field.current_value) &&
      input instanceof HTMLInputElement
        ? ownMenu(input)
        : null;
    if (
      !(input instanceof HTMLInputElement) ||
      !menu?.matches("[role=listbox]") ||
      menuRows(menu).length
    ) {
      fields.push(field);
      continue;
    }
    if (opened++ >= MAX_OPENED || !openMenu(input)) {
      fields.push(field);
      continue;
    }
    const rows = await until(() => {
      const now = ownMenu(input);
      const found = now ? menuRows(now) : [];
      return found.length ? found : null;
    }, ROWS_MS);
    const options = [...new Set((rows ?? []).map(rowText).filter(Boolean))];
    fields.push(options.length ? { ...field, options } : field);
    // Most menus close when their box loses focus. Escape is only for one that stays open, and
    // never in a dialog, which may close on it too.
    input.blur();
    await wait(POLL_MS);
    if (input.getAttribute("aria-expanded") === "true" && !around(input, DIALOGS)) {
      closeMenu(input);
    }
  }
  if (back instanceof HTMLElement && back !== document.body) back.focus({ preventScroll: true });
  return { ...scan, fields };
}

// Comboboxes go last so the typed text is still in focus when the user looks.
const order = (field: FormField) => (field.kind === "combobox" ? 1 : 0);

export async function fill(
  fields: FormField[],
  sheet: AnswerSheet,
  resume: Resume | null,
  scan: Pick<Extraction, "root" | "elements">,
): Promise<FillSummary> {
  clearHighlights();
  const picks = !isPlatform(location.href);
  let filled = 0;
  let flagged = 0;
  // The page may have re-rendered while Teky was answering; only what's still in the form the
  // user opened counts.
  const live = (key: string) =>
    scan.root.isConnected
      ? (scan.elements.get(key) ?? []).filter((e) => e.isConnected && within(scan.root, e))
      : [];
  for (const field of [...fields].sort((a, b) => order(a) - order(b))) {
    const elements = live(field.key);
    const target = outlineTarget(elements, field);
    const answer = sheet.answers.find((a) => a.field_key === field.key);
    // What the user typed while Teky was answering counts, not what was there at extraction.
    const now = elements.length
      ? cleanValue(currentValue(field.kind, elements))
      : field.current_value;
    let outcome: Outcome | null = null;
    if (answer) {
      // One at a time: a dropdown's menu has to open and close before the next one's.
      outcome = await apply(field, elements, now, answer, resume, picks);
    } else if (field.required && !hasValue(now)) {
      const reason = sheet.unanswered.find((u) => u.field_key === field.key)?.reason;
      outcome = {
        tone: "missing",
        text: reason ? `Needs you: ${reason}` : "Needs you",
        filled: false,
      };
    }
    if (!outcome) continue;
    if (outcome.filled) filled++;
    if (outcome.tone !== "ok") flagged++;
    if (target) mark(target, outcome.tone, outcome.text);
  }
  const look = flagged ? `, ${flagged} need${flagged === 1 ? "s" : ""} a look` : "";
  summarize(
    `Teky filled ${filled} field${filled === 1 ? "" : "s"}${look} — review then submit yourself.`,
  );
  return { filled, flagged, page_url: location.href };
}
