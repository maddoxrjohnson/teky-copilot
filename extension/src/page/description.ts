// Reads the job description off the listing the user has open, and nothing else: no form
// values, no profile, no other part of the page. Runs only when the user clicks "Send this job
// to Teky", and only reads; it never clicks "show more", scrolls or loads anything.
import { clean, shown } from "./extract";

// Long enough for any real posting; the API takes up to 30,000.
export const DESCRIPTION_LIMIT = 20_000;

// Where each board puts the description, most specific first. Tried in this order, since the
// broad ones can also match a result card's snippet higher up a search page.
export const KNOWN = [
  // LinkedIn job view, and the panel beside search results
  ".jobs-description__content",
  ".jobs-box__html-content",
  "#job-details",
  ".show-more-less-html__markup",
  // Indeed viewjob
  "#jobDescriptionText",
  // Handshake job page
  "[data-hook=job-description]",
  "[class*=jobDescription]",
  // Hiring Cafe, and boards that name it plainly
  "[class*=job-description]",
  "[data-testid*=description]",
];

const REGIONS = "main, article, [role=main]";
const BLOCKS = new Set([
  "P",
  "DIV",
  "SECTION",
  "ARTICLE",
  "UL",
  "OL",
  "LI",
  "H1",
  "H2",
  "H3",
  "H4",
  "H5",
  "H6",
  "BR",
  "TR",
  "BLOCKQUOTE",
  "PRE",
]);
const SKIPPED = new Set([
  "SCRIPT",
  "STYLE",
  "NOSCRIPT",
  "TEMPLATE",
  "SVG",
  "BUTTON",
  "INPUT",
  "SELECT",
  "TEXTAREA",
  "FORM",
  "NAV",
  "IFRAME",
]);
// Under this, a container is a teaser or a heading, not the posting.
const MIN_TEXT = 200;

export interface ListingDescription {
  text: string;
  // "known" when a board's own description container was found, else the largest block of prose.
  found: "known" | "fallback";
}

// Visible text with its paragraphs and list items kept apart, the way a reader sees it.
export function readableText(root: Element): string {
  const lines: string[] = [];
  let line = "";
  const flush = () => {
    const text = clean(line);
    if (text) lines.push(text);
    line = "";
  };
  const walk = (node: Node) => {
    if (node.nodeType === Node.TEXT_NODE) {
      line += node.textContent ?? "";
      return;
    }
    if (!(node instanceof Element) || SKIPPED.has(node.tagName.toUpperCase())) return;
    if (node !== root && !shown(node)) return;
    const block = BLOCKS.has(node.tagName.toUpperCase());
    if (block) flush();
    if (node.tagName === "LI") line += "- ";
    node.childNodes.forEach(walk);
    if (block) flush();
  };
  walk(root);
  flush();
  return lines.join("\n").slice(0, DESCRIPTION_LIMIT);
}

function known(): Element | null {
  for (const selector of KNOWN) {
    const found = [...document.querySelectorAll(selector)].find(
      (el) => shown(el) && readableText(el).length >= MIN_TEXT,
    );
    if (found) return found;
  }
  return null;
}

// The block holding the most paragraph and list text, inside the page's main content.
function largestBlock(): Element | null {
  const totals = new Map<Element, number>();
  for (const piece of document.querySelectorAll(`:is(${REGIONS}) :is(p, li)`)) {
    if (!shown(piece) || piece.closest("form, nav, header, footer, aside")) continue;
    const owner = piece.tagName === "LI" ? piece.parentElement?.parentElement : piece.parentElement;
    if (!owner?.closest(REGIONS)) continue;
    totals.set(owner, (totals.get(owner) ?? 0) + clean(piece.textContent).length);
  }
  let best: Element | null = null;
  let most = MIN_TEXT - 1;
  for (const [el, total] of totals) {
    if (total > most) [best, most] = [el, total];
  }
  return best;
}

export function extractDescription(): ListingDescription | null {
  const container = known();
  if (container) return { text: readableText(container), found: "known" };
  const block = largestBlock();
  return block ? { text: readableText(block), found: "fallback" } : null;
}
