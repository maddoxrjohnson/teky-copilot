// A port of backend/src/teky/apply/extract_fields.js, limited to the one form or dialog the user
// has open, plus the clean-up normalize_fields does on the Python side.
import type { FieldKind, FieldValue, FormField, PageContext } from "../types";

export const CONTROLS = "input, select, textarea";
const SKIPPED_TYPES = new Set(["hidden", "submit", "button", "reset", "image", "password"]);
const KINDS: Record<string, FieldKind> = {
  email: "email",
  tel: "tel",
  url: "url",
  date: "date",
  month: "date",
  file: "file",
  radio: "radio",
  checkbox: "checkbox",
};
export const DIALOGS = "dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]";

type Control = HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement;

export const clean = (s: string | null | undefined) => (s ?? "").replace(/\s+/g, " ").trim();
const quote = (s: string) => `"${s.replace(/["\\]/g, "\\$&")}"`;

// The element around this one, stepping out of a shadow root to its host.
const parentOf = (node: Element): Element | null =>
  node.parentElement ?? (node.parentNode instanceof ShadowRoot ? node.parentNode.host : null);

// Where an element's ids and label[for] resolve: its own shadow root, else the page.
const rootOf = (node: Node): Document | ShadowRoot => {
  const root = node.getRootNode();
  return root instanceof ShadowRoot ? root : document;
};

// Matches under node, open shadow roots included; a host's shadow content comes right after it.
export function deepAll(node: ParentNode, selector: string): Element[] {
  const found: Element[] = [];
  if (node instanceof Element && node.shadowRoot) found.push(...deepAll(node.shadowRoot, selector));
  for (const el of node.querySelectorAll("*")) {
    if (el.matches(selector)) found.push(el);
    if (el.shadowRoot) found.push(...deepAll(el.shadowRoot, selector));
  }
  return found;
}

// Only a scope with a usable control in an open shadow root is read through them; an icon or an
// editor's overlay with a shadow root of its own changes nothing.
const shadowControls = (root: Element) =>
  [root, ...root.querySelectorAll("*")].some(
    (el) => el.shadowRoot && deepAll(el.shadowRoot, CONTROLS).some((c) => usable(c)),
  );

const query = (node: ParentNode, selector: string, deep: boolean) =>
  deep ? deepAll(node, selector) : [...node.querySelectorAll(selector)];

// An id as the element's own root resolves it, else as each root further out does: a component's
// input may point at a menu its outer component draws.
export function byIdNear(el: Element, id: string): Element | null {
  for (let scope = rootOf(el); ; scope = rootOf(scope.host)) {
    const found = scope.getElementById(id);
    if (found || !(scope instanceof ShadowRoot)) return found;
  }
}

// contains(), but also for an element in a shadow root somewhere under root.
export function within(root: Element, el: Element): boolean {
  for (let node: Element | null = el; node;) {
    if (root.contains(node)) return true;
    const outer = node.getRootNode();
    node = outer instanceof ShadowRoot ? outer.host : null;
  }
  return false;
}

// The nearest element around this one that matches, following slots and out of shadow roots: what
// a click on it also reaches, or a radiogroup a component draws around the radios it slots in.
export function around(el: Element, selector: string): Element | null {
  for (
    let node = el.assignedSlot ?? parentOf(el);
    node;
    node = node.assignedSlot ?? parentOf(node)
  ) {
    if (node.matches(selector)) return node;
  }
  return null;
}

// Document order across shadow roots, with a host's shadow content before its own children.
function precedes(a: Element, b: Element): boolean {
  const chain = (el: Element) => {
    const hosts = [el];
    for (let root = el.getRootNode(); root instanceof ShadowRoot; root = root.host.getRootNode()) {
      hosts.push(root.host);
    }
    return hosts;
  };
  const ours = chain(a);
  const theirs = chain(b);
  for (const [i, x] of ours.entries()) {
    const j = theirs.findIndex((y) => y.getRootNode() === x.getRootNode());
    if (j < 0) continue;
    const y = theirs[j] as Element;
    if (x === y) return i < j;
    return !!(x.compareDocumentPosition(y) & Node.DOCUMENT_POSITION_FOLLOWING);
  }
  return false;
}

export function shown(el: Element | null): boolean {
  if (!el) return false;
  if (typeof el.checkVisibility === "function") {
    return el.checkVisibility({ visibilityProperty: true });
  }
  // jsdom has no checkVisibility. A slotted element shows where its slot does.
  for (let node: Element | null = el; node; node = node.assignedSlot ?? parentOf(node)) {
    if (node instanceof HTMLElement && node.hidden) return false;
    const style = getComputedStyle(node);
    if (style.display === "none") return false;
    if (node === el && style.visibility === "hidden") return false;
  }
  return true;
}

// File inputs are usually hidden behind a styled "Attach" button, so their wrapper decides.
const usable = (el: Element) =>
  el instanceof HTMLInputElement && el.type === "file" ? shown(el.parentElement) : shown(el);

// Ported from backend/src/teky/apply/site_widget.js: the site's own search box or job-alert
// sign-up, which is never part of an application.
const ALERT_BUTTON =
  /^\s*((create|set( up)?|get|save|sign up( for)?)( (a|an|my|new|job|email))* alerts?|subscribe|get notified)\s*$/i;
const DISMISS = /^\s*(close|cancel|dismiss|no thanks|[x\u00d7\u2715])?\s*$/i;
function siteWidget(el: Element): boolean {
  if (el.matches("[type=search]") || el.closest("[role=search]")) return true;
  for (let node = el.parentElement; node && node !== document.body; node = node.parentElement) {
    const buttons = [
      ...node.querySelectorAll("button, [role=button], input[type=submit], input[type=button]"),
    ].map(
      (b) => b.textContent || (b as HTMLInputElement).value || b.getAttribute("aria-label") || "",
    );
    if (!buttons.length) continue;
    const rest = buttons.filter((b) => !DISMISS.test(b));
    return rest.length > 0 && rest.every((b) => ALERT_BUTTON.test(b));
  }
  return false;
}

// What a slot shows: the host's children given to it, else its own fallback content.
function slotted(slot: HTMLSlotElement): Node[] {
  const root = slot.getRootNode();
  if (!(root instanceof ShadowRoot)) return [...slot.childNodes];
  if (typeof slot.assignedNodes === "function") return slot.assignedNodes({ flatten: true });
  const given = [...root.host.childNodes].filter((n) =>
    n instanceof Element ? (n.getAttribute("slot") ?? "") === slot.name : !slot.name,
  );
  return given.length ? given : [...slot.childNodes];
}

const NOT_TEXT = `${CONTROLS}, button, [role=listbox], [role=option], script, style`;

// The text a node shows, read in place: a component's label may hold a slot for its host's text,
// and cloning a page's custom elements would run the page's own code.
const shownText = (node: Node, top = false): string => {
  if (node instanceof HTMLSlotElement) {
    return ` ${slotted(node)
      .map((n) => shownText(n))
      .join(" ")} `;
  }
  if (node instanceof Element) {
    if (!top && node.matches(NOT_TEXT)) return "";
    return [...node.childNodes].map((n) => shownText(n)).join("");
  }
  return node.nodeType === Node.TEXT_NODE ? (node.textContent ?? "") : "";
};

const textOf = (node: Element | null): string => (node ? clean(shownText(node, true)) : "");

const byIds = (ids: string | null, scope: Document | ShadowRoot = document) =>
  clean(
    (ids ?? "")
      .split(/\s+/)
      .filter(Boolean)
      .map((id) => textOf(scope.getElementById(id)))
      .join(" "),
  );

const isUnique = (selector: string, scope: ParentNode = document) => {
  try {
    return scope.querySelectorAll(selector).length === 1;
  } catch {
    return false;
  }
};

const cssPath = (el: Element, scope: Document | ShadowRoot) => {
  const parts: string[] = [];
  for (let node: Element | null = el; node && node !== document.body; node = node.parentElement) {
    if (node.id && isUnique(`#${CSS.escape(node.id)}`, scope)) {
      parts.unshift(`#${CSS.escape(node.id)}`);
      return parts.join(" > ");
    }
    const tag = node.tagName.toLowerCase();
    const parent = node.parentElement ?? node.parentNode;
    const siblings = parent ? [...parent.children] : [node];
    const same = siblings.filter((c) => c.tagName === node?.tagName);
    parts.unshift(same.length > 1 ? `${tag}:nth-of-type(${same.indexOf(node) + 1})` : tag);
  }
  return scope === document ? `body > ${parts.join(" > ")}` : parts.join(" > ");
};

// An element in a shadow root is named by its host's key, then by its own within that root.
const hostPrefix = (el: Element) => {
  const scope = rootOf(el);
  return scope instanceof ShadowRoot ? `${keyFor(scope.host)} >>> ` : "";
};

const localKey = (el: Element) => {
  const scope = rootOf(el);
  if (el.id && isUnique(`#${CSS.escape(el.id)}`, scope)) return `#${CSS.escape(el.id)}`;
  const name = el.getAttribute("name");
  const byName = name && `${el.tagName.toLowerCase()}[name=${quote(name)}]`;
  if (byName && isUnique(byName, scope)) return byName;
  return cssPath(el, scope);
};

export const keyFor = (el: Element): string => `${hostPrefix(el)}${localKey(el)}`;

interface LabelRef {
  text: string;
  node: Element | null;
}

// Workday's dropdowns say "Select One Required" for a label, and the question sits in a legend.
const PROMPT_WORDS = /\b(?:select one|required)\b/gi;

// Once answered, the same dropdown says "No Required": its own value is no question either.
const ariaLabel = (el: Element): string => {
  let text = (el.getAttribute("aria-label") ?? "").replace(PROMPT_WORDS, "");
  // A button shows its text; CVS keeps the answer's id in its value.
  const shows = clean(
    el.tagName === "BUTTON" ? el.textContent : (el as HTMLInputElement).value || el.textContent,
  );
  if (shows) text = text.split(shows).join(" ");
  return clean(text);
};

const ownLabel = (el: Element): LabelRef => {
  const scope = rootOf(el);
  const labelledBy = el.getAttribute("aria-labelledby");
  if (labelledBy && byIds(labelledBy, scope)) {
    const first = labelledBy.split(/\s+/).find(Boolean) ?? "";
    return { text: byIds(labelledBy, scope), node: scope.getElementById(first) };
  }
  const forLabel = el.id ? scope.querySelector(`label[for=${quote(el.id)}]`) : null;
  if (forLabel && textOf(forLabel)) return { text: textOf(forLabel), node: forLabel };
  const wrapping = el.closest("label");
  if (wrapping) {
    const caption = wrapping.querySelector("[class*=label]:not(:has(input, select, textarea))");
    const node = caption && textOf(caption) ? caption : wrapping;
    if (textOf(node)) return { text: textOf(node), node };
  }
  return { text: ariaLabel(el), node: null };
};

// "Select Gender" names a dropdown by asking for it.
const PROMPT_VERB = /^(?:[Ss]elect|[Cc]hoose|[Pp]ick)\s+(?=\p{Lu})/u;

// A component may carry its control's name on itself rather than on the control in its shadow
// root, or on a component further out that wraps the one holding the control. Further out, a
// host holding any other control is a group or a form, whose name isn't this control's.
const hostLabel = (el: Element): string => {
  for (let root = el.getRootNode(), first = true; root instanceof ShadowRoot; first = false) {
    const host = root.host;
    if (!first && deepAll(host, CONTROLS).some((c) => c !== el && usable(c))) return "";
    const name = clean(host.getAttribute("aria-label")).replace(PROMPT_VERB, "");
    if (name) return name;
    root = host.getRootNode();
  }
  return "";
};

// A required mark alone, left when a label's own text didn't come through, names nothing.
const worded = (label: string) => (/[\p{L}\p{N}]/u.test(label) ? label : "");

// An option drawn as a button or an ARIA radio: its text, else what it's named; a component's
// radio may keep its text in its own shadow root and name itself with a label attribute.
export const choiceText = (el: Element): string =>
  textOf(el) ||
  clean(el.getAttribute("aria-label")) ||
  clean(el.getAttribute("label")) ||
  byIds(el.getAttribute("aria-labelledby"), rootOf(el));

const DROP_PROMPT = /^(?:choose|select|browse for) (?:a )?files? or drop (?:it|them|files?) here$/i;

const LABELISH = "label, legend, [class*=label], [class*=Label], [class*=question], [class*=title]";
const HELPISH = "[class*=description], [class*=help], [class*=hint], [class*=instruction], small";

// `skip` leaves out label-like text that only belongs to the control's widget.
const questionContainer = (
  members: Element[],
  root: Element,
  deep = false,
  skip: (n: Element) => boolean = () => false,
) => {
  const all = (node: Element) => query(node, CONTROLS, deep).filter(usable);
  let node = members[0] ? parentOf(members[0]) : null;
  for (let depth = 0; node && node !== document.body && depth < 6; depth++) {
    const controls = all(node).filter((c) => !members.some((m) => m === c || m.contains(c)));
    if (controls.length) return null;
    const label = query(node, LABELISH, deep).find(
      (n) =>
        !n.querySelector(CONTROLS) &&
        !members.some((m) => within(n, m)) &&
        !skip(n) &&
        // In a group, a label tied to one input names that option, not the question.
        !(
          members.length > 1 &&
          n instanceof HTMLLabelElement &&
          n.control &&
          members.includes(n.control)
        ) &&
        textOf(n),
    );
    if (label) return { node, label };
    if (node === root) return null;
    node = parentOf(node);
  }
  return null;
};

const REQUIRED_MARK = ".required, [class*=required], abbr[title=required]";
// Inside a label, the mark is an asterisk, "required" or an icon; an element with more words in it
// only wraps the label's text (Spotlight's "required-group" sits on every field, required or not).
const isMark = (el: Element) => !/[a-z]/i.test(textOf(el).replace(/required/gi, ""));
const markedRequired = (node: Element | null) =>
  !!node &&
  (node.matches(REQUIRED_MARK) ||
    [...node.querySelectorAll(REQUIRED_MARK)].some((m) => rootOf(m) === document || isMark(m)));

const helpFor = (
  members: Element[],
  container: { node: Element } | null,
  labelNode: Element | null,
) => {
  // react-select points describedby at its own "Select..." placeholder, which isn't help.
  const notPlaceholder = (id: string) => !/placeholder/i.test(id);
  const describedIds = (m: Element) =>
    (m.getAttribute("aria-describedby") ?? "").split(/\s+/).filter(notPlaceholder).join(" ");
  const described = members.map((m) => byIds(describedIds(m), rootOf(m))).join(" ");
  if (clean(described)) return clean(described);
  // Greenhouse's convention, which sits outside the select's own container.
  const byConvention = members
    .map((m) => (m.id ? byIds(`${m.id}-description`, rootOf(m)) : ""))
    .join(" ");
  if (clean(byConvention)) return clean(byConvention);
  if (!container) return null;
  const help = [...container.node.querySelectorAll(HELPISH)].find(
    (n) => n !== labelNode && !(labelNode && n.contains(labelNode)) && !n.querySelector(CONTROLS),
  );
  return help ? textOf(help) || null : null;
};

export const optionLabel = (input: Element) =>
  ownLabel(input).text || (input as HTMLInputElement).value;

const comboValue = (el: Control): FieldValue => {
  const control = el.closest("[class*=control], [class*=Control]") ?? el.parentElement;
  if (!control) return el.value || null;
  const multi = [...control.querySelectorAll("[class*=multi-value__label], [class*=multiValue]")];
  if (multi.length) return multi.map(textOf);
  const single = control.querySelector("[class*=single-value], [class*=singleValue]");
  return single ? textOf(single) : el.value || null;
};

// A menu's rows, also when each is a component that draws its role=option in its own shadow root,
// or one with no role at all.
export function menuRows(menu: Element): Element[] {
  const rows = deepAll(menu, "[role=option]");
  if (rows.length) return rows;
  return [...menu.children].filter((c) => c.localName.includes("-") && textOf(c));
}

// A row's text, which a component's row may only show through its slots.
export const rowText = (row: Element) => clean(row.textContent) || textOf(row);

const comboOptions = (el: Element) => {
  const id = el.getAttribute("aria-controls") ?? el.getAttribute("aria-owns");
  const box = id ? byIdNear(el, id) : null;
  return box ? menuRows(box).map(textOf).filter(Boolean) : [];
};

const SEARCHY = "input[type=search], [role=search]";

const POPUP = "[role=listbox], [role=menu], [role=dialog]";

// An application gives itself away with an email, phone, file or free-text box (type=text ones say so
// through autocomplete, whose tel tokens come as tel-national, tel-local and so on); a search form's
// filters never do.
const APPLICATION_SIGN =
  'input[type=email], input[type=tel], input[type=file], textarea, [autocomplete~=email i], [autocomplete^=tel i], [autocomplete*=" tel" i]';

const searchBoxes = (root: Element, deep = false) => [
  ...query(root, SEARCHY, deep),
  ...query(root, "[role=combobox]", deep).filter((c) =>
    /search/i.test(`${ownLabel(c).text} ${c.getAttribute("placeholder") ?? ""}`),
  ),
];

const isFillable = (c: Element) => usable(c) && !SKIPPED_TYPES.has((c as HTMLInputElement).type);

// A form with a search box is a search form unless it also asks for an email, phone, file or free text;
// a picker's search box inside a popup in the form doesn't count.
const isSearch = (form: Element, deep = false) => {
  if (form.matches(SEARCHY)) return true;
  const boxes = searchBoxes(form, deep);
  const real = boxes.filter((c) => {
    const popup = c.closest(POPUP);
    return !(popup && popup !== form && form.contains(popup));
  });
  if (!real.length) return false;
  const others = query(form, CONTROLS, deep).filter(
    (c) => isFillable(c) && !boxes.some((b) => b === c || b.contains(c)),
  );
  return !others.some((c) => c.matches(APPLICATION_SIGN));
};

// Some ATSes (Ashby) render the application as plain divs with no <form>; they still mark the
// container, so only a container that says it's a form counts, never loose inputs.
const FORMLESS = "[role=form], [class*=application-form], [id*=application-form]";

// A picker's dropdown inside a form or application container: it holds a search box and every usable
// control in it is one of those boxes, so it isn't the scope; the form around it is.
const isPickerPopup = (d: Element) => {
  if (!d.parentElement?.closest(`form, ${FORMLESS}`)) return false;
  const boxes = searchBoxes(d);
  if (!boxes.length) return false;
  return [...d.querySelectorAll(CONTROLS)]
    .filter(isFillable)
    .every((c) => boxes.some((b) => b === c || b.contains(c)));
};

const busiest = (candidates: Iterable<Element>, deep = false) => {
  let best: Element | null = null;
  let most = 0;
  for (const el of candidates) {
    if (isSearch(el, deep)) continue;
    const count = query(el, CONTROLS, deep).filter(usable).length;
    if (count > most) [best, most] = [el, count];
  }
  return best;
};

// The innermost open dialog wins, then the form the user is typing in, then the busiest form.
// With none of those open there is nothing of the user's to fill, so nothing is read.
export function findScope(): Element | null {
  const dialogs = [...document.querySelectorAll(DIALOGS)].filter(
    (d) => shown(d) && d.querySelector(CONTROLS) && !isPickerPopup(d),
  );
  const innermost = dialogs.filter((d) => !dialogs.some((o) => o !== d && d.contains(o)));
  const top = innermost[innermost.length - 1];
  if (top) return top;
  const typing = document.activeElement?.closest("form");
  if (typing && !isSearch(typing)) return typing;
  const found =
    busiest(document.querySelectorAll("form")) ?? busiest(document.querySelectorAll(FORMLESS));
  return shadowControls(document.body) ? findShadowScope() : found;
}

// A form built from web components may hold its controls in open shadow roots, or sit in one,
// where the light DOM can't count them. On a page with such controls, forms are looked for
// through the shadow roots too, plus a custom element that names itself a form
// (<x-application-form>), since these often have no <form> at all. The most controls wins, so a
// footer's job-alert form doesn't beat the application; on a tie a <form> does.
function findShadowScope(): Element | null {
  const everything = deepAll(document.body, "*");
  const forms = everything.filter((el) => el.matches("form"));
  const formless = everything.filter((el) => el.matches(FORMLESS));
  const named = everything.filter((el) => /-form$/.test(el.localName));
  return busiest([...forms, ...formless, ...named], true);
}

// LinkedIn's "Select an option" carries itself as its value, so an empty value isn't enough.
export const PLACEHOLDER = /^[-\s]*(?:select|choose|pick)\b|^-+$/i;
const isPlaceholder = (option: HTMLOptionElement, index: number) =>
  option.value === "" || (index === 0 && PLACEHOLDER.test(clean(option.textContent)));

const isPicked = (choice: Element) =>
  choice.getAttribute("aria-pressed") === "true" ||
  choice.getAttribute("aria-checked") === "true" ||
  /(^|[\s_-])(selected|active|checked)/i.test(choice.className);

const chosenOptions = (el: HTMLSelectElement) =>
  [...el.options].filter((o, i) => !o.disabled && !isPlaceholder(o, i));

// What a field's elements hold right now. Filling reads it again, since the user may have
// typed or picked something while Teky was working out its answers.
export function currentValue(kind: FieldKind, members: Element[]): FieldValue {
  const el = members[0];
  if (!el) return null;
  if (el instanceof HTMLSelectElement) {
    const chosen = chosenOptions(el)
      .filter((o) => o.selected)
      .map(textOf);
    return el.multiple ? chosen : (chosen[0] ?? null);
  }
  if (kind === "radio" || kind === "checkbox") {
    if (!(el instanceof HTMLInputElement)) {
      const picked = members.find(isPicked);
      return picked ? choiceText(picked) : null;
    }
    const checked = members.filter((m) => (m as HTMLInputElement).checked).map(optionLabel);
    return kind === "radio" ? (checked[0] ?? null) : checked;
  }
  if (kind === "combobox") return comboValue(el as Control);
  if (el instanceof HTMLInputElement && el.type === "file") {
    const files = [...(el.files ?? [])].map((f) => f.name);
    return files.length ? files : null;
  }
  return (el as Control).value || null;
}

interface Pending {
  members: Element[];
  key: string;
  kind: FieldKind;
  options?: string[];
  optionKeys?: string[];
  value: FieldValue;
  labelOverride?: LabelRef;
  required?: boolean;
}

// The legend naming these controls: the closest fieldset's, or with `outward`, the first one
// found while the fieldsets around them hold nothing else. Workday puts a checkbox group's
// legend one fieldset further out than the boxes.
function legendFor(members: Element[], { outward }: { outward: boolean }): Element | null {
  const onlyOurs = (set: Element) =>
    [...set.querySelectorAll(CONTROLS)].filter(usable).every((c) => members.includes(c));
  let set = members[0]?.closest("fieldset") ?? null;
  for (; set && onlyOurs(set); set = set.parentElement?.closest("fieldset") ?? null) {
    const legend = set.querySelector("legend");
    if (legend && textOf(legend)) return legend;
    if (!outward) break;
  }
  return null;
}

// Boxes held together only by the fieldset around them, when it holds nothing else and a
// heading asks the question: Workday's have no name, Ashby's each carry their own option label
// as one. Not by a [role=group]: Workday's entry sections are those. Boxes with no question
// over them, or two alike, may be questions of their own. Names only count within the
// fieldset: two questions may each offer "None".
const lonelyName = (c: Element, root: Element) => {
  const name = c.getAttribute("name");
  const scope = c.closest("fieldset") ?? (rootOf(c) === rootOf(root) ? root : rootOf(c));
  return !name || scope.querySelectorAll(`input[type=checkbox][name=${quote(name)}]`).length === 1;
};

// A fieldset seldom has an id, so its path would be positional; a question wrapper that names
// itself (Ashby's data-field-path) is steadier when the form shifts.
function groupKey(node: Element, boxes: Element[]): string {
  const key = keyFor(node);
  const path = node.closest("[data-field-path]")?.getAttribute("data-field-path");
  const wrapper = path && `[data-field-path=${quote(path)}]`;
  const positional = key.startsWith("body > ") || key.includes(":nth-of-type(");
  const ours =
    wrapper &&
    isUnique(wrapper) &&
    document.querySelectorAll(`${wrapper} input[type=checkbox]`).length === boxes.length;
  return positional && ours ? wrapper : key;
}

// The name selector under the nearest element around all the boxes, if that finds only them.
// In a shadow root the selector is checked there, and the host's key goes in front.
function scopedKey(boxes: Element[], exact: string): string | null {
  const first = boxes[0];
  if (!first) return null;
  let node = first.parentElement;
  while (node && !boxes.every((b) => node?.contains(b))) node = node.parentElement;
  const key = node && `${localKey(node)} ${exact}`;
  return key && rootOf(first).querySelectorAll(key).length === boxes.length
    ? `${hostPrefix(first)}${key}`
    : null;
}

function unnamedGroup(el: Element, root: Element): { node: Element; boxes: Element[] } | null {
  const node = el.closest("fieldset");
  // Workday's dropdowns are buttons, but a fieldset holding one asks more than the boxes.
  const all = `${CONTROLS}, button[aria-haspopup=listbox]`;
  const controls = node ? [...node.querySelectorAll(all)].filter(usable) : [];
  const boxes = controls.filter(
    (c) =>
      c.matches("input[type=checkbox]") && lonelyName(c, root) && c.closest("fieldset") === node,
  );
  if (!node || boxes.length < 2 || boxes.length !== controls.length) return null;
  const labels = boxes.map(optionLabel);
  if (labels.some((l) => !l) || new Set(labels).size !== labels.length) return null;
  // The question is a legend, or a title inside this fieldset (not one further out) over all
  // the boxes, not one box's own caption.
  const found = questionContainer(boxes, root);
  const titled = found && boxes.every((b) => found.node.contains(b)) && node.contains(found.label);
  return legendFor(boxes, { outward: true }) || titled ? { node, boxes } : null;
}

export interface Extraction {
  root: Element;
  fields: FormField[];
  // The elements behind each key, so filling never looks a key up again across the whole page.
  elements: Map<string, Element[]>;
}

export function extractFields(root: Element): Extraction {
  const deep = shadowControls(root);
  const $$ = (node: ParentNode, selector: string) => query(node, selector, deep);
  const headings = $$(root, "h1, h2, h3, h4, [role=heading]");
  const headingFor = (el: Element) => {
    let found: Element | null = null;
    for (const h of headings) {
      if (precedes(h, el)) found = h;
    }
    return found;
  };
  let fileBoxes: Element[] | null = null;
  // A dropzone's own prompt, and the help it points at, say nothing of which file it wants.
  const widgetText = (el: Element, own: LabelRef) => (n: Element) =>
    DROP_PROMPT.test(textOf(n)) ||
    !!own.node?.contains(n) ||
    (el.getAttribute("aria-describedby") ?? "")
      .split(/\s+/)
      .some((id) => id && byIdNear(el, id) === n);

  const raw: { anchor: Element; field: FormField }[] = [];
  const elements = new Map<string, Element[]>();
  const push = ({
    members,
    key,
    kind,
    options,
    optionKeys,
    value,
    labelOverride,
    required,
  }: Pending) => {
    const el = members[0];
    if (!el) return;
    if (!elements.has(key)) elements.set(key, members);
    const own = labelOverride ?? ownLabel(el);
    const container = questionContainer(members, root, deep);
    let label = own.text;
    let labelNode = own.node;
    const heading = headingFor(el);
    const section = heading ? textOf(heading) || null : null;
    // A dropzone labels its file input with its own prompt. The question around it names the
    // file instead, else the section heading over it, when that heads no other file box.
    if (kind === "file" && DROP_PROMPT.test(label)) {
      const asked = questionContainer(members, root, deep, widgetText(el, own));
      fileBoxes ??= $$(root, "input[type=file]").filter(usable);
      const alone = fileBoxes.filter((f) => headingFor(f) === heading).length === 1;
      if (asked) [label, labelNode] = [textOf(asked.label), asked.label];
      else if (section && alone) [label, labelNode] = [section, null];
    }
    if (!label || (members.length > 1 && !labelOverride?.text)) {
      const group = el.closest("[role=radiogroup], [role=group]");
      const groupLabel =
        (group &&
          (byIds(group.getAttribute("aria-labelledby"), rootOf(group)) ||
            clean(group.getAttribute("aria-label")))) ||
        "";
      // A group's own label beats a section's legend further out.
      const legend = legendFor(members, { outward: !groupLabel });
      if (legend && textOf(legend)) [label, labelNode] = [textOf(legend), legend];
      else if (groupLabel) label = groupLabel;
      else if (container) [label, labelNode] = [textOf(container.label), container.label];
    }
    raw.push({
      anchor: el,
      field: {
        key,
        label:
          worded(label) ||
          clean(el.getAttribute("placeholder")) ||
          hostLabel(el) ||
          el.getAttribute("name") ||
          "",
        kind,
        required:
          !!required ||
          members.some(
            (m) => (m as Control).required || m.getAttribute("aria-required") === "true",
          ) ||
          markedRequired(labelNode),
        options: options ?? [],
        option_keys: optionKeys ?? [],
        current_value: value,
        section,
        help_text: helpFor(members, container, labelNode),
      },
    });
  };

  const seenGroups = new Set<string>();
  const seenBoxes = new Set<Element>();
  for (const el of $$(root, CONTROLS) as Control[]) {
    const type = (el.getAttribute("type") ?? "text").toLowerCase();
    if (el instanceof HTMLInputElement && SKIPPED_TYPES.has(type)) continue;
    if (!usable(el) || siteWidget(el)) continue;

    if (el instanceof HTMLSelectElement) {
      push({
        members: [el],
        key: keyFor(el),
        kind: "select",
        options: chosenOptions(el).map(textOf),
        value: currentValue("select", [el]),
      });
    } else if (el instanceof HTMLTextAreaElement) {
      push({
        members: [el],
        key: keyFor(el),
        kind: "textarea",
        value: currentValue("textarea", [el]),
      });
    } else if (type === "radio" || type === "checkbox") {
      if (seenBoxes.has(el)) continue;
      const claimed = el.getAttribute("name");
      // Before the name check: another group may have claimed a box with this one's name.
      const unnamed = type === "checkbox" && lonelyName(el, root) ? unnamedGroup(el, root) : null;
      // Names group boxes only within one tree, so a component's boxes are its own.
      const tree = rootOf(el) === rootOf(root) ? root : rootOf(el);
      const host = hostPrefix(el);
      if (!unnamed && type === "radio" && claimed && seenGroups.has(`radio:${host}${claimed}`)) {
        continue;
      }
      const name = unnamed ? null : claimed;
      if (name && type === "radio") seenGroups.add(`radio:${host}${name}`);
      // A checkbox name may repeat across questions ("None"), so a named checkbox group is the
      // boxes of that name that no group held together by its fieldset has taken.
      const members = name
        ? [...tree.querySelectorAll(`input[type=${type}][name=${quote(name)}]`)].filter(
            (m) =>
              usable(m) &&
              (type === "radio" ||
                !(seenBoxes.has(m) || (lonelyName(m, root) && unnamedGroup(m, root)))),
          )
        : unnamed
          ? unnamed.boxes
          : [el];
      members.forEach((m) => seenBoxes.add(m));
      const exact = `input[type=${type}][name=${quote(name ?? "")}]`;
      // The name may also sit on boxes another group took; then no name selector is ours alone.
      const shared =
        type === "checkbox" && !!name && tree.querySelectorAll(exact).length !== members.length;
      const scoped = shared && members.length > 1 ? scopedKey(members, exact) : null;
      const key = unnamed
        ? `${groupKey(unnamed.node, unnamed.boxes)} input[type=checkbox]`
        : scoped
          ? scoped
          : name && (members.length > 1 || (!el.id && !shared))
            ? `${host}${exact}`
            : keyFor(el);
      // A lone checkbox ("I agree...") is its own question, with itself as the one option.
      push({
        members,
        key,
        kind: type,
        options: members.map(optionLabel),
        optionKeys: members.map(keyFor),
        value: currentValue(type, members),
        labelOverride: members.length > 1 ? { text: "", node: null } : undefined,
      });
    } else if (el.getAttribute("role") === "combobox" || el.closest("[role=combobox]")) {
      push({
        members: [el],
        key: keyFor(el),
        kind: "combobox",
        options: comboOptions(el),
        value: currentValue("combobox", [el]),
      });
    } else {
      const input = el as HTMLInputElement;
      const kind = KINDS[type] ?? "text";
      push({
        members: [el],
        key: keyFor(el),
        kind,
        options: input.list ? [...input.list.querySelectorAll("option")].map((o) => o.value) : [],
        value: currentValue(kind, [el]),
      });
    }
  }

  // Yes/No and other choices drawn as plain buttons. Picking one takes a click, which is the
  // user's to make, but the question still belongs on the sheet so it gets flagged.
  const groups = new Set<Element>();
  for (const button of $$(root, "button, [role=radio]")) {
    if (!shown(button) || button.closest("[role=listbox], form[role=search]")) continue;
    const parent = button.parentElement;
    if (!parent || groups.has(parent)) continue;
    const choices = [...parent.children].filter(
      (c) => c.tagName === "BUTTON" || c.getAttribute("role") === "radio",
    );
    if (choices.length < 2 || choices.length !== parent.children.length) continue;
    const texts = choices.map(textOf);
    const isGroup =
      parent.matches("[role=radiogroup], [role=group]") ||
      choices.some((c) => c.hasAttribute("aria-pressed") || c.getAttribute("role") === "radio") ||
      (texts.length === 2 && texts.includes("Yes") && texts.includes("No"));
    if (!isGroup) continue;
    groups.add(parent);
    push({
      members: choices,
      key: keyFor(parent),
      kind: "radio",
      options: texts,
      optionKeys: choices.map(keyFor),
      value: currentValue("radio", choices),
      labelOverride: { text: "", node: null },
    });
  }

  // ARIA radios whose group sits further out than their parent, as when a component slots them
  // into a radiogroup in its shadow root.
  const ariaGroups = new Map<Element, Element[]>();
  for (const radio of $$(root, "[role=radio]")) {
    if (radio.matches(CONTROLS) || radio.querySelector(CONTROLS)) continue;
    if (!shown(radio) || radio.closest("[role=listbox]")) continue;
    if (radio.parentElement && groups.has(radio.parentElement)) continue;
    const group = around(radio, "[role=radiogroup]");
    // A group that also holds native radios is read through those.
    if (group && within(root, group) && !group.querySelector("input[type=radio]"))
      ariaGroups.set(group, [...(ariaGroups.get(group) ?? []), radio]);
  }
  for (const [group, choices] of ariaGroups) {
    const scope = rootOf(group);
    const asks = (n: Element | null) =>
      !!n && (n.hasAttribute("required") || n.getAttribute("aria-required") === "true");
    const ids = group.getAttribute("aria-labelledby");
    const first = ids?.split(/\s+/).find(Boolean);
    push({
      members: choices,
      key: keyFor(group),
      kind: "radio",
      options: choices.map(choiceText),
      optionKeys: choices.map(keyFor),
      value: currentValue("radio", choices),
      labelOverride: {
        text: byIds(ids, scope) || clean(group.getAttribute("aria-label")),
        node: first ? byIdNear(group, first) : null,
      },
      required: asks(group) || (scope instanceof ShadowRoot && asks(scope.host)),
    });
  }

  raw.sort((a, b) => (precedes(a.anchor, b.anchor) ? -1 : 1));
  return { root, fields: normalizeFields(raw.map((r) => r.field)), elements };
}

const REQUIRED_SUFFIX = /\s*(?:[*✱]+|\(required\))\s*$/i;
const helpText = (text: string | null) => {
  const cleaned = clean(text);
  // react-select points aria-describedby at its "Select..." placeholder.
  return !cleaned || /^select\W*$/i.test(cleaned) ? null : cleaned;
};

export const cleanValue = (value: FieldValue): FieldValue =>
  Array.isArray(value)
    ? value.map(clean).filter(Boolean)
    : value === null
      ? null
      : clean(value) || null;

export function normalizeFields(raw: FormField[]): FormField[] {
  const seen = new Set<string>();
  const fields: FormField[] = [];
  for (const item of raw) {
    if (seen.has(item.key)) continue;
    seen.add(item.key);
    let label = clean(item.label);
    let required = item.required;
    if (REQUIRED_SUFFIX.test(label)) {
      label = label.replace(REQUIRED_SUFFIX, "");
      required = true;
    }
    const picks = new Map<string, string>();
    item.options.forEach((option, i) => {
      const text = clean(option);
      if (text && !picks.has(text)) picks.set(text, item.option_keys[i] ?? "");
    });
    const value = cleanValue(item.current_value);
    fields.push({
      ...item,
      label: label || item.key,
      required,
      options: [...picks.keys()],
      option_keys: [...picks.values()].filter(Boolean),
      current_value: value,
      section: clean(item.section) || null,
      help_text: helpText(item.help_text),
    });
  }
  return fields;
}

const COMPANY =
  "[class*=company-name], [class*=companyName], [data-testid*=company], [class*=employer]";

// Just enough of the page to pick the right packet: its address, the posting title and company.
export function pageContext(): PageContext {
  const heading = [...document.querySelectorAll("h1")].find((h) => shown(h) && textOf(h));
  const company = [...document.querySelectorAll(COMPANY)].find((n) => shown(n) && textOf(n));
  return {
    url: location.href,
    title: (heading && textOf(heading)) || clean(document.title) || null,
    company: company ? textOf(company) : null,
  };
}
