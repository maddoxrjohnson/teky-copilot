export type Tone = "ok" | "warn" | "missing";

const COLORS: Record<Tone, string> = { ok: "#2563eb", warn: "#d97706", missing: "#dc2626" };

interface Mark {
  element: HTMLElement;
  tone: Tone;
  text: string;
  outline: string;
  outlineOffset: string;
  badge: HTMLElement;
}

let host: HTMLElement | null = null;
let layer: ShadowRoot | null = null;
let marks: Mark[] = [];
let frame = 0;

const STYLE = `
  .badge, .summary {
    font: 12px/1.3 system-ui, sans-serif;
    color: #fff;
    box-shadow: 0 1px 3px rgb(0 0 0 / 0.3);
  }
  .badge {
    position: absolute;
    padding: 1px 6px;
    border-radius: 4px;
    white-space: nowrap;
    max-width: 320px;
    overflow: hidden;
    text-overflow: ellipsis;
    pointer-events: none;
  }
  .summary {
    position: fixed;
    right: 16px;
    bottom: 16px;
    max-width: 320px;
    padding: 12px 14px;
    border-radius: 8px;
    background: #111827;
    pointer-events: auto;
    display: flex;
    gap: 10px;
    align-items: flex-start;
  }
  .summary button {
    font: inherit;
    color: inherit;
    background: transparent;
    border: 1px solid #6b7280;
    border-radius: 4px;
    padding: 0 6px;
    cursor: pointer;
  }
`;

function ensureLayer(): ShadowRoot {
  if (layer && host?.isConnected) return layer;
  host = document.createElement("teky-copilot");
  host.style.cssText = "position:absolute;top:0;left:0;width:0;height:0;z-index:2147483647";
  // Closed, so the site's own scripts can't read the badges, which can hold answers the user
  // hasn't put in the form.
  layer = host.attachShadow({ mode: "closed" });
  const style = document.createElement("style");
  style.textContent = STYLE;
  layer.append(style);
  document.documentElement.append(host);
  window.addEventListener("scroll", schedule, { capture: true, passive: true });
  window.addEventListener("resize", schedule, { passive: true });
  return layer;
}

function place(mark: Mark) {
  const rect = mark.element.getBoundingClientRect();
  // Over the field's top-right corner, so the question text on the left stays readable.
  const left = rect.right - mark.badge.offsetWidth;
  mark.badge.style.left = `${Math.max(0, left) + window.scrollX}px`;
  mark.badge.style.top = `${Math.max(0, rect.top + window.scrollY - 18)}px`;
}

function schedule() {
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = 0;
    marks.forEach(place);
  });
}

export function mark(element: HTMLElement, tone: Tone, text: string) {
  const root = ensureLayer();
  const badge = document.createElement("div");
  badge.className = "badge";
  badge.style.background = COLORS[tone];
  badge.textContent = text;
  badge.title = text;
  root.append(badge);
  const entry: Mark = {
    element,
    tone,
    text,
    outline: element.style.outline,
    outlineOffset: element.style.outlineOffset,
    badge,
  };
  element.style.outline = `2px solid ${COLORS[tone]}`;
  element.style.outlineOffset = "2px";
  marks.push(entry);
  place(entry);
}

export function summarize(text: string) {
  const root = ensureLayer();
  root.querySelector(".summary")?.remove();
  const box = document.createElement("div");
  box.className = "summary";
  box.setAttribute("role", "status");
  const message = document.createElement("span");
  message.textContent = text;
  const dismiss = document.createElement("button");
  dismiss.type = "button";
  dismiss.textContent = "Dismiss";
  dismiss.addEventListener("click", clearHighlights);
  box.append(message, dismiss);
  root.append(box);
}

export function clearHighlights() {
  for (const m of marks) {
    m.element.style.outline = m.outline;
    m.element.style.outlineOffset = m.outlineOffset;
  }
  marks = [];
  window.removeEventListener("scroll", schedule, { capture: true });
  window.removeEventListener("resize", schedule);
  host?.remove();
  host = null;
  layer = null;
}

export function currentMarks(): { element: HTMLElement; tone: Tone; text: string }[] {
  return marks.map(({ element, tone, text }) => ({ element, tone, text }));
}

export function summaryText(): string | null {
  return layer?.querySelector(".summary span")?.textContent ?? null;
}
