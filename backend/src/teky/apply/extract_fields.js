// `siteWidget` is supplied by form.py, which wraps this function.
() => {
  const CONTROLS = "input, select, textarea";
  const SKIPPED_TYPES = new Set(["hidden", "submit", "button", "reset", "image", "password"]);
  const KINDS = {
    email: "email",
    tel: "tel",
    url: "url",
    date: "date",
    month: "date",
    file: "file",
    radio: "radio",
    checkbox: "checkbox",
  };

  const clean = (s) => (s || "").replace(/\s+/g, " ").trim();
  const quote = (s) => `"${s.replace(/["\\]/g, "\\$&")}"`;

  const textOf = (node) => {
    if (!node) return "";
    const copy = node.cloneNode(true);
    copy
      .querySelectorAll(`${CONTROLS}, button, [role=listbox], [role=option], script, style`)
      .forEach((n) => n.remove());
    return clean(copy.textContent);
  };

  const byIds = (ids) =>
    clean(
      (ids || "")
        .split(/\s+/)
        .map((id) => textOf(document.getElementById(id)))
        .join(" "),
    );

  // Some forms (Ashby's) put a fresh UUID in ids and names on every page load. A key holding one
  // would never find its field again when the reviewed form is filled the second time, so the
  // UUID is matched around instead. Null when nothing but the UUID is left to match on.
  const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
  const attrSelector = (attr, value) => {
    if (!UUID.test(value)) return `[${attr}=${quote(value)}]`;
    const parts = value.split(new RegExp(UUID.source, "gi"));
    const first = parts[0];
    const last = parts.length > 1 ? parts[parts.length - 1] : "";
    const middle = parts.slice(1, -1).filter(Boolean);
    const selector = [
      first && `[${attr}^=${quote(first)}]`,
      ...middle.map((part) => `[${attr}*=${quote(part)}]`),
      last && `[${attr}$=${quote(last)}]`,
    ]
      .filter(Boolean)
      .join("");
    return selector || null;
  };
  // Ashby names a custom question "<load's UUID>_<question's UUID>", so matching around both
  // finds every such question, or only this one while it happens to be alone. Tried first; it
  // assumes only the first UUID changes from one load to the next.
  const afterFirstUuid = (attr, value) => {
    const first = UUID.exec(value);
    if (!first) return null;
    const before = value.slice(0, first.index);
    const after = value.slice(first.index + first[0].length);
    if (!UUID.test(after)) return null;
    return `${before ? `[${attr}^=${quote(before)}]` : ""}[${attr}$=${quote(after)}]`;
  };
  // Workday numbers its ids in render order (input-14), so they change from one visit to the
  // next. Its data-automation-id attributes stay put.
  const COUNTER_ID = /^input-\d+$/;
  const automationSelector = (el) => {
    const id = el.getAttribute("data-automation-id");
    return id ? `[data-automation-id=${quote(id)}]` : null;
  };
  const idSelector = (el) => {
    if (COUNTER_ID.test(el.id)) return null;
    if (!UUID.test(el.id)) return `#${CSS.escape(el.id)}`;
    const around = attrSelector("id", el.id);
    return around && `${el.tagName.toLowerCase()}${around}`;
  };

  const isUnique = (selector) => {
    try {
      return document.querySelectorAll(selector).length === 1;
    } catch {
      return false;
    }
  };

  const cssPath = (el) => {
    const parts = [];
    for (let node = el; node && node !== document.body; node = node.parentElement) {
      const byId = node.id && idSelector(node);
      if (byId && isUnique(byId)) {
        parts.unshift(byId);
        return parts.join(" > ");
      }
      const byAutomation = automationSelector(node);
      if (byAutomation && isUnique(byAutomation)) {
        parts.unshift(byAutomation);
        return parts.join(" > ");
      }
      const tag = node.tagName.toLowerCase();
      const same = [...node.parentElement.children].filter((c) => c.tagName === node.tagName);
      parts.unshift(same.length > 1 ? `${tag}:nth-of-type(${same.indexOf(node) + 1})` : tag);
    }
    return `body > ${parts.join(" > ")}`;
  };

  const keyFor = (el) => {
    const byId = el.id && idSelector(el);
    if (byId && isUnique(byId)) return byId;
    const name = el.getAttribute("name");
    const nameSelector = name && attrSelector("name", name);
    const byName = nameSelector && `${el.tagName.toLowerCase()}${nameSelector}`;
    if (byName && isUnique(byName)) return byName;
    const byAutomation = automationSelector(el);
    if (byAutomation && isUnique(byAutomation)) return byAutomation;
    return cssPath(el);
  };

  const shown = (el) => el.checkVisibility({ visibilityProperty: true });
  // File inputs are usually hidden behind a styled "Attach" button, so their wrapper decides.
  // Tom Select keeps the real select for submitting; its -ts-control box is the question.
  const tomBacked = (el) => {
    if (el.tagName !== "SELECT" || !el.classList.contains("tomselected")) return false;
    const box = el.nextElementSibling?.matches(".ts-wrapper")
      ? el.nextElementSibling.querySelector("input[role=combobox]")
      : null;
    return !!box && shown(box);
  };
  const usable = (el) =>
    !tomBacked(el) && (el.type === "file" ? shown(el.parentElement) : shown(el));

  // Workday's dropdowns say "Select One Required" for a label, and the question sits in a legend.
  const PROMPT_WORDS = /\b(?:select one|required)\b/gi;
  // Once answered, the same dropdown says "No Required": its own value is no question either.
  const ariaLabel = (el) => {
    let text = (el.getAttribute("aria-label") || "").replace(PROMPT_WORDS, "");
    // A button shows its text; CVS keeps the answer's id in its value.
    const shows = clean(el.tagName === "BUTTON" ? el.textContent : el.value || el.textContent);
    if (shows) text = text.split(shows).join(" ");
    return clean(text);
  };
  const ownLabel = (el) => {
    const labelledBy = el.getAttribute("aria-labelledby");
    if (byIds(labelledBy)) {
      return { text: byIds(labelledBy), node: document.getElementById(labelledBy.split(/\s+/)[0]) };
    }
    const forLabel = el.id && document.querySelector(`label[for=${quote(el.id)}]`);
    if (forLabel && textOf(forLabel)) return { text: textOf(forLabel), node: forLabel };
    const wrapping = el.closest("label");
    if (wrapping) {
      // Lever wraps the whole question in a <label>, attach button and all; its caption is the
      // first label-classed element inside.
      const caption = wrapping.querySelector("[class*=label]:not(:has(input, select, textarea))");
      const node = caption && textOf(caption) ? caption : wrapping;
      if (textOf(node)) return { text: textOf(node), node };
    }
    return { text: ariaLabel(el), node: null };
  };

  const LABELISH = "label, legend, [class*=label], [class*=Label], [class*=question], [class*=title]";
  const HELPISH = "[class*=description], [class*=help], [class*=hint], [class*=instruction], small";

  // The closest ancestor that holds this field's controls and no others: its label-like text is
  // the question, the way Lever and Ashby lay out custom questions without <label for>.
  const questionContainer = (members) => {
    // Workday's dropdowns are buttons, but they're questions of their own all the same.
    const all = (node) =>
      [...node.querySelectorAll(`${CONTROLS}, button[aria-haspopup=listbox]`)].filter(usable);
    let node = members[0].parentElement;
    for (let depth = 0; node && node !== document.body && depth < 6; depth++) {
      const controls = all(node).filter((c) => !members.some((m) => m === c || m.contains(c)));
      if (controls.length) return null;
      const label = [...node.querySelectorAll(LABELISH)].find(
        (n) =>
          !n.querySelector(CONTROLS) &&
          !members.some((m) => n.contains(m)) &&
          // In a group, a label tied to one input names that option, not the question.
          !(members.length > 1 && members.includes(n.control)) &&
          textOf(n),
      );
      if (label) return { node, label };
      node = node.parentElement;
    }
    return null;
  };

  // The legend naming these controls: the closest fieldset's, or with `outward`, the first one
  // found while the fieldsets around them hold nothing else. Workday puts a checkbox group's
  // legend one fieldset further out than the boxes.
  const legendFor = (members, { outward }) => {
    const onlyOurs = (set) =>
      [...set.querySelectorAll(CONTROLS)].filter(usable).every((c) => members.includes(c));
    let set = members[0].closest("fieldset");
    for (; set && onlyOurs(set); set = set.parentElement?.closest("fieldset")) {
      const legend = set.querySelector("legend");
      if (legend && textOf(legend)) return legend;
      if (!outward) break;
    }
    return null;
  };

  const REQUIRED_MARK = ".required, [class*=required], abbr[title=required]";
  const markedRequired = (node) =>
    !!node && (node.matches(REQUIRED_MARK) || !!node.querySelector(REQUIRED_MARK));

  const helpFor = (members, container, labelNode) => {
    // react-select points describedby at its own "Select..." placeholder, which isn't help.
    const notPlaceholder = (id) => !/placeholder/i.test(id);
    const describedIds = (m) =>
      (m.getAttribute("aria-describedby") || "").split(/\s+/).filter(notPlaceholder).join(" ");
    const described = members.map((m) => byIds(describedIds(m))).join(" ");
    if (clean(described)) return clean(described);
    // Greenhouse's convention, which sits outside the select's own container.
    const byConvention = members
      .map((m) => (m.id ? byIds(m.id + "-description") : ""))
      .join(" ");
    if (clean(byConvention)) return clean(byConvention);
    if (!container) return null;
    const help = [...container.node.querySelectorAll(HELPISH)].find(
      (n) => n !== labelNode && !n.contains(labelNode) && !n.querySelector(CONTROLS),
    );
    return help ? textOf(help) || null : null;
  };

  const headings = [...document.querySelectorAll("h2, h3, h4, [role=heading]")];
  const sectionFor = (el) => {
    let found = null;
    for (const h of headings) {
      if (h.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) found = h;
    }
    return found ? textOf(found) || null : null;
  };

  const optionLabel = (input) => {
    const label = ownLabel(input).text;
    return label || input.value;
  };

  const comboValue = (el) => {
    const control = el.closest("[class*=control], [class*=Control]") || el.parentElement;
    // Tom Select draws a pick as an item beside the emptied input, with its × to remove it.
    const items = [...control.querySelectorAll(".item[data-ts-item]")];
    if (items.length) {
      const texts = items.map((item) => {
        const copy = item.cloneNode(true);
        copy.querySelectorAll(".remove").forEach((n) => n.remove());
        return textOf(copy);
      });
      return control.closest(".ts-wrapper.multi") ? texts : texts[0];
    }
    // The chip and its label can both match, so labels win and each chip counts once.
    const labels = [...control.querySelectorAll("[class*=multi-value__label]")];
    const multi = labels.length ? labels : [...control.querySelectorAll("[class*=multiValue]")];
    if (multi.length) return multi.map(textOf);
    const single = control.querySelector("[class*=single-value], [class*=singleValue]");
    return single ? textOf(single) : el.value || null;
  };

  // Workday's prompts: a search box that opens a list, with the picks shown as chips beside it.
  const PROMPT =
    "input[data-automation-id=searchBox], [data-automation-id=multiselectInputContainer] input";
  const isPrompt = (el) => el.matches(PROMPT);
  const promptValue = (el) => {
    const field = el.closest("[data-automation-id^=formField-]") || el.parentElement.parentElement;
    const chips = [...field.querySelectorAll("[data-automation-id=selectedItem]")].map(
      (chip) => chip.getAttribute("data-automation-label") || textOf(chip),
    );
    return chips.filter(Boolean);
  };
  // Workday's date boxes: one input per part (month, day, year) in a wrapper.
  const DATE_WRAPPER = "[data-automation-id=dateInputWrapper]";
  const DATE_PARTS = "input[data-automation-id^=dateSection][data-automation-id$=-input]";

  // Bots fill every box they find; a person never sees this one.
  const isHoneypot = (el) =>
    el.getAttribute("data-automation-id") === "beecatcher" ||
    /for robots only/i.test(ownLabel(el).text);

  const comboOptions = (el) => {
    const id = el.getAttribute("aria-controls") || el.getAttribute("aria-owns");
    const box = id && document.getElementById(id);
    return box ? [...box.querySelectorAll("[role=option]")].map(textOf).filter(Boolean) : [];
  };

  // LinkedIn's "Select an option" carries itself as its value, so an empty value isn't enough.
  const PLACEHOLDER = /^[-\s]*(?:select|choose|pick)\b|^-+$/i;
  const isPlaceholder = (option, index) =>
    option.value === "" || (index === 0 && PLACEHOLDER.test(clean(option.textContent)));

  const raw = [];
  const anchors = [];
  const push = (members, field) => {
    const own = field.labelOverride ?? ownLabel(members[0]);
    const container = questionContainer(members);
    let label = own.text;
    let labelNode = own.node;
    // Greenhouse labels its hidden file input with the word on the button next to it.
    const buttonWord = members[0].type === "file" && /^(attach|upload( file)?|browse)$/i.test(label);
    const ownGroupLabel = members.length > 1 && !!field.labelOverride?.text;
    if (!label || (members.length > 1 && !ownGroupLabel) || buttonWord) {
      const group = members[0].closest("[role=radiogroup], [role=group]");
      const groupLabel =
        (group &&
          (byIds(group.getAttribute("aria-labelledby")) ||
            clean(group.getAttribute("aria-label")))) ||
        "";
      // A group's own label beats a section's legend further out.
      const legend = legendFor(members, { outward: !groupLabel });
      if (legend && textOf(legend)) [label, labelNode] = [textOf(legend), legend];
      else if (groupLabel) {
        label = groupLabel;
        const first = (group.getAttribute("aria-labelledby") || "").split(/\s+/)[0];
        labelNode = (first && document.getElementById(first)) || labelNode;
      }
      else if (container) [label, labelNode] = [textOf(container.label), container.label];
      else if (!label) label = own.text;
    }
    const el = members[0];
    anchors.push(el);
    raw.push({
      key: field.key,
      label: label || clean(el.getAttribute("placeholder")) || el.getAttribute("name") || "",
      kind: field.kind,
      required:
        members.some((m) => m.required || m.getAttribute("aria-required") === "true") ||
        markedRequired(labelNode),
      options: field.options || [],
      option_keys: field.optionKeys || [],
      current_value: field.value ?? null,
      section: sectionFor(el),
      help_text: helpFor(members, container, labelNode),
      // -1 when the attribute is missing. Browsers ignore it on number, date and similar boxes.
      max_length:
        ["text", "search", "textarea", "email", "tel", "url"].includes(el.type) &&
        ["text", "textarea", "email", "tel", "url"].includes(field.kind) &&
        el.maxLength > 0
          ? el.maxLength
          : null,
    });
  };

  // Boxes held together only by the fieldset around them, when it holds nothing else and a
  // heading asks the question: Workday's have no name, Ashby's each carry their own option label
  // as one. Not by a [role=group]: Workday's entry sections are those. Boxes with no question
  // over them, or two alike, may be questions of their own. Names only count within the
  // fieldset: two questions may each offer "None".
  const lonelyName = (c) => {
    const name = c.getAttribute("name");
    const scope = c.closest("fieldset") || document;
    return (
      !name || scope.querySelectorAll(`input[type=checkbox][name=${quote(name)}]`).length === 1
    );
  };
  // A fieldset seldom has an id, so its path would be positional; a question wrapper that
  // names itself (Ashby's data-field-path) is steadier when the form shifts.
  const groupKey = (node, boxes) => {
    const key = keyFor(node);
    const path = node.closest("[data-field-path]")?.getAttribute("data-field-path");
    const wrapper = path && `[data-field-path=${quote(path)}]`;
    const positional = key.startsWith("body > ") || key.includes(":nth-of-type(");
    const ours =
      wrapper &&
      isUnique(wrapper) &&
      document.querySelectorAll(`${wrapper} input[type=checkbox]`).length === boxes.length;
    return positional && ours ? wrapper : key;
  };
  // The name selector under the nearest element around all the boxes, if that finds only them.
  const scopedKey = (boxes, exact) => {
    let node = boxes[0].parentElement;
    while (node && !boxes.every((b) => node.contains(b))) node = node.parentElement;
    const key = node && `${keyFor(node)} ${exact}`;
    return key && document.querySelectorAll(key).length === boxes.length ? key : null;
  };
  const unnamedGroup = (el) => {
    const node = el.closest("fieldset");
    // Workday's dropdowns are buttons, but a fieldset holding one asks more than the boxes.
    const all = `${CONTROLS}, button[aria-haspopup=listbox]`;
    const controls = node ? [...node.querySelectorAll(all)].filter(usable) : [];
    const boxes = controls.filter(
      (c) => c.matches("input[type=checkbox]") && lonelyName(c) && c.closest("fieldset") === node,
    );
    if (boxes.length < 2 || boxes.length !== controls.length) return null;
    const labels = boxes.map(optionLabel);
    if (labels.some((l) => !l) || new Set(labels).size !== labels.length) return null;
    // The question is a legend, or a title inside this fieldset (not one further out) over all
    // the boxes, not one box's own caption.
    const found = questionContainer(boxes);
    const titled =
      found && boxes.every((b) => found.node.contains(b)) && node.contains(found.label);
    return legendFor(boxes, { outward: true }) || titled ? { node, boxes } : null;
  };

  const seenGroups = new Set();
  const seenBoxes = new Set();
  const seenDates = new Set();
  for (const el of document.querySelectorAll(CONTROLS)) {
    const type = (el.getAttribute("type") || "text").toLowerCase();
    if (el.tagName === "INPUT" && SKIPPED_TYPES.has(type)) continue;
    // react-select mirrors each dropdown in an input like this only to block an empty submit.
    if (el.getAttribute("aria-hidden") === "true" && el.tabIndex === -1) continue;
    if (!usable(el) || isHoneypot(el) || siteWidget(el)) continue;

    const dateWrapper = el.matches(DATE_PARTS) && el.closest(DATE_WRAPPER);
    if (dateWrapper) {
      if (seenDates.has(dateWrapper)) continue;
      seenDates.add(dateWrapper);
      const parts = [...dateWrapper.querySelectorAll(DATE_PARTS)];
      const values = parts.map((p) => p.value.trim());
      const own = ownLabel(parts[0]);
      push(parts, {
        key: keyFor(dateWrapper),
        kind: "date",
        value: values.some(Boolean) ? values.join("/") : null,
        // "Month" names the box, not the question.
        labelOverride: own.node ? own : { text: "", node: null },
      });
    } else if (el.tagName === "SELECT") {
      const options = [...el.options].filter((o, i) => !o.disabled && !isPlaceholder(o, i));
      const chosen = options.filter((o) => o.selected).map(textOf);
      push([el], {
        key: keyFor(el),
        kind: "select",
        options: options.map(textOf),
        value: el.multiple ? chosen : chosen[0] ?? null,
      });
    } else if (el.tagName === "TEXTAREA") {
      push([el], { key: keyFor(el), kind: "textarea", value: el.value || null });
    } else if (type === "radio" || type === "checkbox") {
      if (seenBoxes.has(el)) continue;
      const claimed = el.getAttribute("name");
      // Before the name check: another group may have claimed a box with this one's name.
      const unnamed = type === "checkbox" && lonelyName(el) ? unnamedGroup(el) : null;
      if (!unnamed && type === "radio" && claimed && seenGroups.has(`radio:${claimed}`)) continue;
      const name = unnamed ? null : claimed;
      if (name && type === "radio") seenGroups.add(`radio:${name}`);
      // A checkbox name may repeat across questions ("None"), so a named checkbox group is the
      // boxes of that name that no group held together by its fieldset has taken.
      const named = name
        ? [...document.querySelectorAll(`input[type=${type}][name=${quote(name)}]`)].filter(
            (m) =>
              usable(m) &&
              (type === "radio" || !(seenBoxes.has(m) || (lonelyName(m) && unnamedGroup(m)))),
          )
        : [];
      const members = name ? named : unnamed ? unnamed.boxes : [el];
      members.forEach((m) => seenBoxes.add(m));
      const exact = name && `input[type=${type}][name=${quote(name)}]`;
      // The name may also sit on boxes another group took; then no name selector is ours alone.
      const shared =
        type === "checkbox" && name && document.querySelectorAll(exact).length !== members.length;
      const scoped = shared && members.length > 1 && scopedKey(members, exact);
      // Matching around a UUID is only safe while it finds the same group and nothing more.
      const around =
        name &&
        !shared &&
        [afterFirstUuid("name", name), attrSelector("name", name)].find(
          (sel) =>
            sel &&
            document.querySelectorAll(`input[type=${type}]${sel}`).length ===
              document.querySelectorAll(exact).length,
        );
      const key = unnamed
        ? `${groupKey(unnamed.node, unnamed.boxes)} input[type=checkbox]`
        : scoped
          ? scoped
          : name && (members.length > 1 || (!el.id && !shared))
          ? around
            ? `input[type=${type}]${around}`
            : exact
          : keyFor(el);
      const checked = members.filter((m) => m.checked).map(optionLabel);
      // A lone checkbox ("I agree...") is its own question, with itself as the one option.
      push(members, {
        key,
        kind: type,
        options: members.map(optionLabel),
        optionKeys: members.map(keyFor),
        value: type === "radio" ? checked[0] ?? null : checked,
        labelOverride: members.length > 1 ? { text: "", node: null } : undefined,
      });
    } else if (isPrompt(el)) {
      const picked = promptValue(el);
      push([el], {
        key: keyFor(el),
        kind: "combobox",
        options: [],
        value: picked.length ? picked : null,
      });
    } else if (el.getAttribute("role") === "combobox" || el.closest("[role=combobox]")) {
      push([el], {
        key: keyFor(el),
        kind: "combobox",
        options: comboOptions(el),
        value: comboValue(el),
      });
    } else {
      const files = type === "file" ? [...el.files].map((f) => f.name) : null;
      push([el], {
        key: keyFor(el),
        kind: KINDS[type] || "text",
        options: el.list ? [...el.list.options].map((o) => o.value) : [],
        value: files ? (files.length ? files : null) : el.value || null,
      });
    }
  }

  // Workday draws its dropdowns as a button that opens a list. One that would also submit
  // its form (no type="button") is never opened, so it isn't offered as a question either.
  for (const button of document.querySelectorAll("button[aria-haspopup=listbox]")) {
    if (!shown(button) || button.closest("[role=listbox]") || siteWidget(button)) continue;
    if (button.type === "submit" && button.form) continue;
    const shownText = textOf(button);
    push([button], {
      key: keyFor(button),
      kind: "combobox",
      options: comboOptions(button),
      value: shownText && !PLACEHOLDER.test(shownText) ? shownText : null,
    });
  }

  // Yes/No and other choices drawn as plain buttons, the way Ashby does them.
  const groups = new Set();
  for (const button of document.querySelectorAll("button, [role=radio]")) {
    if (!shown(button) || button.closest("[role=listbox], form[role=search]")) continue;
    if (button.matches("[aria-haspopup=listbox]")) continue;
    const parent = button.parentElement;
    if (groups.has(parent)) continue;
    // Ashby keeps the answer in a hidden checkbox next to its two buttons.
    const children = [...parent.children].filter(shown);
    const choices = children.filter(
      (c) => c.tagName === "BUTTON" || c.getAttribute("role") === "radio",
    );
    if (choices.length < 2 || choices.length !== children.length) continue;
    const texts = choices.map(textOf);
    const isGroup =
      parent.matches("[role=radiogroup], [role=group]") ||
      choices.some((c) => c.hasAttribute("aria-pressed") || c.getAttribute("role") === "radio") ||
      (texts.length === 2 && texts.includes("Yes") && texts.includes("No"));
    if (!isGroup) continue;
    groups.add(parent);
    const picked = choices.find(
      (c) =>
        c.getAttribute("aria-pressed") === "true" ||
        c.getAttribute("aria-checked") === "true" ||
        /(^|[\s_-])(selected|active|checked)/i.test(c.className),
    );
    push(choices, {
      key: keyFor(parent),
      kind: "radio",
      options: texts,
      optionKeys: choices.map(keyFor),
      value: picked ? textOf(picked) : null,
      labelOverride: { text: "", node: null },
    });
  }

  const order = raw.map((_, i) => i);
  order.sort((a, b) =>
    anchors[a].compareDocumentPosition(anchors[b]) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1,
  );
  return order.map((i) => raw[i]);
}
