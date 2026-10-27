import type { Answer, AnswerSheet, FileRef, FillSummary, FormField, Resume } from "../types";
import { clean, cleanValue, currentValue, optionLabel, type Extraction } from "./extract";
import { clearHighlights, mark, summarize, type Tone } from "./highlight";

const REVIEW_BELOW = 0.75;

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
function setValue(el: TextControl, value: string, { blur = true } = {}) {
  const proto = Object.getPrototypeOf(el) as object;
  el.focus({ preventScroll: true });
  Object.getOwnPropertyDescriptor(proto, "value")?.set?.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
  el.dispatchEvent(new Event("change", { bubbles: true }));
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

function attach(input: HTMLInputElement, resume: Resume) {
  const bytes = Uint8Array.from(atob(resume.base64), (c) => c.charCodeAt(0));
  const transfer = new DataTransfer();
  transfer.items.add(new File([bytes], resume.name, { type: "application/pdf" }));
  input.files = transfer.files;
  input.dispatchEvent(new Event("input", { bubbles: true }));
  input.dispatchEvent(new Event("change", { bubbles: true }));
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

function apply(
  field: FormField,
  elements: Element[],
  now: FormField["current_value"],
  answer: Answer,
  resume: Resume | null,
): Outcome {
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
      // Button-style choices only change on a click, and clicking is the user's job.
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
      // Typing narrows the list, and most typeaheads drop the text on blur, so focus stays put
      // and choosing the entry is left to the user. Until they do, nothing is filled.
      const wanted = asText(answer.value);
      setValue(first, wanted, { blur: false });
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

// Comboboxes go last so the typed text is still in focus when the user looks.
const order = (field: FormField) => (field.kind === "combobox" ? 1 : 0);

export function fill(
  fields: FormField[],
  sheet: AnswerSheet,
  resume: Resume | null,
  scan: Pick<Extraction, "root" | "elements">,
): FillSummary {
  clearHighlights();
  let filled = 0;
  let flagged = 0;
  // The page may have re-rendered while Teky was answering; only what's still in the form the
  // user opened counts.
  const live = (key: string) =>
    scan.root.isConnected
      ? (scan.elements.get(key) ?? []).filter((e) => e.isConnected && scan.root.contains(e))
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
      outcome = apply(field, elements, now, answer, resume);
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
