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

const hostOf = (url: string) => {
  try {
    // "linkedin.com." is the same site.
    return new URL(url).hostname.replace(/\.$/, "");
  } catch {
    return "";
  }
};

const onHost = (host: string, domain: string) => host === domain || host.endsWith(`.${domain}`);

export const isLinkedIn = (url: string) => onHost(hostOf(url), "linkedin.com");

// The job boards Teky must never act on for the user: on these it only types, and every pick
// and press is left to them.
const PLATFORMS = [
  "linkedin.com",
  "linkedin.cn",
  "lnkd.in",
  "licdn.com",
  "joinhandshake.com",
  "joinhandshake.co.uk",
  "hiring.cafe",
  "hiringcafe.com",
];
// Indeed runs a site per country: indeed.com, indeed.co.uk, indeed.com.br, indeed.de.
const INDEED = /(^|\.)indeed(\.[a-z]{2,3}){1,2}$/;

export const isPlatform = (url: string) => {
  const host = hostOf(url);
  return PLATFORMS.some((domain) => onHost(host, domain)) || INDEED.test(host);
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

// /jobs/view/<id>, or the job open beside a search or collection: ?currentJobId=<id>.
export function linkedInJobId(pageUrl: string): string | null {
  try {
    const url = new URL(pageUrl);
    return (
      jobIdIn(url.pathname) ?? url.searchParams.get("currentJobId")?.match(/^\d+$/)?.[0] ?? null
    );
  } catch {
    return null;
  }
}

const jobIdIn = (path: string | null | undefined) =>
  path?.match(/\/jobs\/view\/(?:[^/?]*-)?(\d+)/)?.[1] ?? null;

const TITLE = "[class*=top-card__job-title], [class*=top-card-layout__title]";
const COMPANY = "[class*=company-name], [class*=companyName], [class*=top-card__company]";

// A card's link often holds the title twice, once hidden for screen readers.
const linkText = (el: Element) =>
  clean(el.querySelector("strong, [aria-hidden=true]")?.textContent) || clean(el.textContent);

// The other lines a job's link or card can carry: its pay, place, age and the labels beside it.
const PAY = /[$£€]|\/(yr|hr|year|hour)\b|\bper (year|hour)\b|\b\d+(\.\d+)?K\b/i;
const LABEL =
  /^(full[- ]time|part[- ]time|contract|temporary|internship|volunteer|other|entry level|associate|mid-senior level|director|executive|not applicable|easy apply|apply|save|saved|viewed|applied|promoted|actively (hiring|recruiting)|be an early applicant)$/i;
export const looksLikeTitle = (text: string) =>
  text.length >= 3 &&
  text.length <= 150 &&
  !PAY.test(text) &&
  !LABEL.test(text) &&
  !NOT_A_PLACE.test(text) &&
  !WORKPLACE.test(text);

const fontSize = (el: Element) => parseFloat(getComputedStyle(el).fontSize) || 0;

type Candidate = { el: Element; title: string; size: number };

// A link that wraps a whole card holds its title in one of its pieces, not in all its text.
function candidatesIn(el: Element): Candidate[] {
  const label = clean(el.getAttribute("aria-label")).replace(/ with verification$/i, "");
  const pieces: [Element, string][] = [
    [el, label],
    ...[...el.querySelectorAll("strong, [aria-hidden=true], h1, h2, h3")].map(
      (n): [Element, string] => [n, clean(n.textContent)],
    ),
    [el, clean(el.textContent)],
  ];
  return pieces
    .filter(([, text]) => looksLikeTitle(text))
    .map(([n, title]) => ({ el, title, size: fontSize(n) }));
}

// Whatever LinkedIn calls its pieces, the job's title is the largest text among them.
function titleElement(jobId: string | null, pageUrl: string): Candidate | null {
  // The open job's own links, in the details pane and on its card in the list. On the job's
  // own page every pill and button links back to it, so a link to where it is says nothing.
  const here = new URL(pageUrl).pathname.replace(/\/$/, "");
  const own = jobId
    ? visible("a[href*='/jobs/view/']").filter((a) => {
        const href = a.getAttribute("href");
        if (jobIdIn(href) !== jobId) return false;
        return new URL(href ?? "", pageUrl).pathname.replace(/\/$/, "") !== here;
      })
    : [];
  // Other extensions draw their own banners on the page; only the job's own links are sure.
  const tiers = [visible(TITLE), own, visible("h1")].map((els) => els.flatMap(candidatesIn));
  const found = tiers.find((tier) => tier.length) ?? [];
  return found.reduce<Candidate | null>(
    (best, c) => (best && best.size >= c.size ? best : c),
    null,
  );
}

const jobsLinkedFrom = (el: Element) =>
  new Set(
    [...el.querySelectorAll("a[href*='/jobs/view/']")].map((a) => jobIdIn(a.getAttribute("href"))),
  );

// The company named closest to the title, never reaching into a box that holds other jobs.
function companyNear(title: Element, jobId: string | null): string | null {
  let node = title.parentElement;
  for (let depth = 0; node && node !== document.body && depth < 10; depth++) {
    const jobs = jobsLinkedFrom(node);
    if (jobs.size > 1 || (jobId && jobs.size === 1 && !jobs.has(jobId))) break;
    const named = visible(COMPANY, node)[0];
    if (named) return linkText(named);
    const link = visible("a[href*='/company/']", node).find((a) => linkText(a));
    if (link) return linkText(link);
    const logo = [...node.querySelectorAll("img[alt]")]
      .map((img) => clean(img.getAttribute("alt")))
      .find((alt) => / logo$/i.test(alt));
    if (logo) return logo.replace(/ logo$/i, "") || null;
    node = node.parentElement;
  }
  return null;
}

// "(3) Platform Engineer | Brindle Systems | LinkedIn" on a job's own page.
function fromDocumentTitle(): { title: string; company: string } | null {
  const parts = clean(document.title.replace(/^\(\d+\+?\)\s*/, ""))
    .split(" | ")
    .map(clean);
  const company = parts.at(-2);
  const title = parts.slice(0, -2).join(" | ");
  if (parts.length < 3 || parts.at(-1) !== "LinkedIn" || !company) return null;
  return looksLikeTitle(title) ? { title, company } : null;
}

const onJobsOwnPage = (pageUrl: string) => /\/jobs\/view\//.test(new URL(pageUrl).pathname);

// LinkedIn renames its classes, so this leans on what it can't: the job id in the address,
// links to the job and the company's page, the logo's alt text and the tab's title.
export function listingTitleCompany(pageUrl = document.URL): {
  title: string | null;
  company: string | null;
} {
  if (!isLinkedIn(pageUrl)) return { title: null, company: null };
  const jobId = linkedInJobId(pageUrl);
  // On the job's own page the tab carries LinkedIn's own name for it. Beside a search it can
  // still name the job looked at before.
  const tab = fromDocumentTitle();
  if (tab && onJobsOwnPage(pageUrl)) return tab;
  const heading = titleElement(jobId, pageUrl);
  return {
    title: heading?.title ?? tab?.title ?? null,
    company: (heading && companyNear(heading.el, jobId)) || tab?.company || null,
  };
}

export function applyButton(pageUrl = document.URL): ApplyButton | null {
  if (!isLinkedIn(pageUrl)) return null;
  const control = applyControl();
  if (!control) return null;
  if (/easy apply/i.test(labelOf(control))) return { kind: "easy_apply", url: null };
  return { kind: "external", url: outsideLink(control, pageUrl) };
}
