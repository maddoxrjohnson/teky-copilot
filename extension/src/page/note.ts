import { NOTE_LIMIT, type NoteResult } from "../types";
import { DIALOGS, clean, shown } from "./extract";
import { clearHighlights, mark, summarize } from "./highlight";

// LinkedIn's message composer, in the overlay bubble or on the messaging page.
const MESSAGING =
  ".msg-overlay-conversation-bubble, .msg-convo-wrapper, .msg-form, [class*=msg-form]";
const OPENED = `${DIALOGS}, ${MESSAGING}`;
const EDITABLE = "textarea, [contenteditable=true], [contenteditable=''], [role=textbox]";

type Box = HTMLTextAreaElement | HTMLElement;

const writable = (el: Element | null): el is Box =>
  el instanceof HTMLTextAreaElement
    ? !el.disabled && !el.readOnly && shown(el)
    : el instanceof HTMLElement && el.isContentEditable && shown(el);

// Only a box in a note dialog or message composer the user opened: the one they're in, or the
// one in the dialog on top. A focused post or comment box elsewhere on the page never counts.
function findBox(): Box | null {
  const active = document.activeElement;
  if (writable(active) && active.closest(OPENED)) return active;
  const opened = [...document.querySelectorAll(OPENED)].filter(shown);
  for (const container of opened.reverse()) {
    const box = [...container.querySelectorAll(EDITABLE)].find(writable);
    if (box) return box;
  }
  return null;
}

// The outermost dialog or conversation around the box: its title is all Teky reads to check
// who the box is for.
const containerOf = (box: Box) =>
  box.closest(DIALOGS) ??
  box.closest(".msg-overlay-conversation-bubble, .msg-convo-wrapper") ??
  box.closest(MESSAGING);

function headingOf(container: Element | null): string | null {
  if (!container) return null;
  const labelled = container.getAttribute("aria-labelledby");
  const byLabel = labelled ? document.getElementById(labelled.split(/\s+/)[0] ?? "") : null;
  const heading = byLabel ?? container.querySelector("h1, h2, h3, [role=heading]");
  return clean(heading?.textContent) || null;
}

const words = (text: string | null) =>
  clean(text)
    .toLowerCase()
    .split(/[^\p{L}\p{N}'’-]+/u)
    .filter(Boolean);

// Only the title names who a box is for. A conversation's history can mention anyone, and
// "Ann" is a fragment of "Joanna", so whole words in the title are all that count.
function mentions(container: Element | null, name: string) {
  if (!container) return false;
  const title = new Set(
    words(`${headingOf(container) ?? ""} ${container.getAttribute("aria-label") ?? ""}`),
  );
  const wanted = words(name);
  return wanted.length > 0 && wanted.every((part) => title.has(part));
}

function write(box: Box, text: string) {
  box.focus({ preventScroll: true });
  if (box instanceof HTMLTextAreaElement) {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set?.call(box, text);
    box.dispatchEvent(new Event("input", { bubbles: true }));
    box.dispatchEvent(new Event("change", { bubbles: true }));
    return;
  }
  // Rich editors (LinkedIn's message box) keep their own model and follow insertText.
  const selection = window.getSelection();
  selection?.selectAllChildren(box);
  const inserted =
    typeof document.execCommand === "function" && document.execCommand("insertText", false, text);
  if (!inserted) {
    box.textContent = text;
    box.dispatchEvent(
      new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }),
    );
  }
}

export interface NoteTarget {
  contact: string;
  // The user said yes to a box that doesn't name the contact, or the tab is the contact's own
  // profile, which settles it for the invitation dialog.
  confirmed: boolean;
  onProfile: boolean;
}

export function insertNote(text: string, target: NoteTarget): NoteResult {
  const box = findBox();
  if (!box) {
    return {
      ok: false,
      error: 'Open the "Add a note" box (or the message box) on LinkedIn first, then try again.',
    };
  }
  const isNote = box instanceof HTMLTextAreaElement && !!box.closest(DIALOGS);
  const container = containerOf(box);
  const sure =
    target.confirmed || mentions(container, target.contact) || (isNote && target.onProfile);
  if (!sure) return { ok: false, confirm: true, heading: headingOf(container) };
  const limit =
    box instanceof HTMLTextAreaElement && box.maxLength > 0
      ? box.maxLength
      : isNote
        ? NOTE_LIMIT
        : null;
  if (limit !== null && text.length > limit) {
    return {
      ok: false,
      error: `This draft is ${text.length} characters and the box takes ${limit}. Shorten it in Teky first.`,
    };
  }
  clearHighlights();
  write(box, text);
  mark(box, "ok", "Teky draft · read it, then send it yourself");
  summarize("Teky inserted your approved draft — read it over, then send it yourself.");
  return { ok: true, target: isNote ? "note" : "message" };
}
