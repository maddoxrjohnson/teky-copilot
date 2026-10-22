// Reads where a LinkedIn job is and what its apply button does, off the listing the user has
// open. Runs only when the user clicks "Send this job to Teky" and only reads: the button is
// never clicked and no link behind it is followed.
import type { ApplyButton } from "../types";
import { clean, shown } from "./extract";

const TOP_CARD =
  "[class*=unified-top-card], [class*=top-card-layout], [class*=job-details-top-card]";
const PLACE = [
  "[class*=top-card__primary-description]",
  "[class*=top-card__tertiary-description]",
  "[class*=top-card__bullet]",
  "[class*=job-location]",
  "[data-testid*=location]",
].join(", ");
// The other things the "City, ST · 2 days ago · 40 applicants" line carries.
const NOT_A_PLACE = /\bago\b|applicant|reposted|promoted|people|clicked|over \d|^\d+$/i;
const WORKPLACE = /^(remote|hybrid|on-?site)$/i;
const APPLY =
  ".jobs-apply-button, [class*=jobs-apply-button] :is(button, a), [data-live-test-job-apply-button]";

export const isLinkedIn = (url: string) => {
  try {
    const host = new URL(url).hostname;
    return host === "linkedin.com" || host.endsWith(".linkedin.com");
  } catch {
    return false;
  }
};

const visible = (selector: string, root: ParentNode = document) =>
  [...root.querySelectorAll(selector)].filter((el) => shown(el) && clean(el.textContent));

// The place before the first "·", with the workplace after it when LinkedIn shows one.
export function listingLocation(): string | null {
  const cards = visible(TOP_CARD);
  const lines = [...visible(PLACE), ...cards.flatMap((card) => visible("p", card))];
  for (const line of lines) {
    const parts = clean(line.textContent).split("·").map(clean).filter(Boolean);
    const place = parts[0];
    if (!place || place.length > 100 || NOT_A_PLACE.test(place) || WORKPLACE.test(place)) continue;
    const pill = cards
      .flatMap((card) => visible("span, li, button", card))
      .map((el) => clean(el.textContent));
    const workplace = [...parts.slice(1), ...pill].find((part) => WORKPLACE.test(part));
    return workplace ? `${place} (${workplace})` : place;
  }
  return null;
}

const labelOf = (el: Element) => `${clean(el.textContent)} ${el.getAttribute("aria-label") ?? ""}`;

function applyControl(): Element | null {
  const known = visible(APPLY)[0];
  if (known) return known;
  // Without LinkedIn's class names: the top card's button that says just that.
  const scopes = visible(TOP_CARD);
  const candidates = (scopes.length ? scopes : [document]).flatMap((scope) =>
    visible("button, a", scope),
  );
  return candidates.find((el) => /^(easy apply|apply)$/i.test(clean(el.textContent))) ?? null;
}

// LinkedIn sends its external Apply through its own redirect, with the company's page as a
// parameter; reading that parameter is as far as it goes.
function outsideLink(control: Element, pageUrl: string): string | null {
  const anchor = control.closest("a[href]") ?? control.querySelector("a[href]");
  const href = anchor?.getAttribute("href");
  if (!href) return null;
  let url: URL;
  try {
    url = new URL(href, pageUrl);
  } catch {
    return null;
  }
  if (isLinkedIn(url.href)) {
    const target = url.searchParams.get("url");
    if (!target) return null;
    try {
      url = new URL(target);
    } catch {
      return null;
    }
    if (isLinkedIn(url.href)) return null;
  }
  return url.protocol === "https:" || url.protocol === "http:" ? url.href : null;
}

export function applyButton(pageUrl = document.URL): ApplyButton | null {
  if (!isLinkedIn(pageUrl)) return null;
  const control = applyControl();
  if (!control) return null;
  if (/easy apply/i.test(labelOf(control))) return { kind: "easy_apply", url: null };
  return { kind: "external", url: outsideLink(control, pageUrl) };
}
