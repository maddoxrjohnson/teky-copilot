// Injected with chrome.scripting only after the user clicks a button in the popup. It does
// nothing on its own: it hangs these functions on the extension's isolated world for the
// popup's follow-up executeScript calls.
import type { AnswerSheet, FillSummary, FormField, Resume } from "../types";
import { extractDescription } from "./description";
import { extractFields, findScope, pageContext, type Extraction } from "./extract";
import { fill, readClosedMenus } from "./fill";
import { applyButton, listingLocation, listingTitleCompany } from "./listing";
import { insertNote } from "./note";

let last: Extraction | null = null;
let filling: Promise<FillSummary> | null = null;

const copilot = {
  pageContext,
  // null when no application form or dialog is open, so nothing else on the page is read.
  extract: async (): Promise<FormField[] | null> => {
    const root = findScope();
    const found = root ? extractFields(root) : null;
    // Opening menus to read them mustn't cut into a fill that's still picking from them.
    last = found && !filling ? await readClosedMenus(found) : found;
    return last?.fields ?? null;
  },
  // Picking from menus takes a while; a second Fill meanwhile waits on the one running rather
  // than filling the same form alongside it.
  fill: (fields: FormField[], sheet: AnswerSheet, resume: Resume | null) => {
    if (!last) return null;
    filling ??= fill(fields, sheet, resume, last).finally(() => {
      filling = null;
    });
    return filling;
  },
  insertNote,
  // The address, title, company, place, description and apply button of the listing open in
  // this tab; nothing else.
  describeListing: () => {
    const page = pageContext();
    const found = listingTitleCompany(page.url);
    return {
      page: { ...page, title: found.title ?? page.title, company: found.company ?? page.company },
      location: listingLocation(),
      description: extractDescription(),
      apply: applyButton(),
    };
  },
};

declare global {
  interface Window {
    tekyCopilot?: typeof copilot;
  }
}

// A second click reuses the first injection, so its highlights can still be cleared. An element
// with id="tekyCopilot" also shows up as window.tekyCopilot, so only an object with our functions
// counts, and ours goes on as an own property that shadows the element.
if (typeof window.tekyCopilot?.extract !== "function") {
  Object.defineProperty(window, "tekyCopilot", { value: copilot, configurable: true });
}
