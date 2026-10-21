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
  const idSelector = (el) => {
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
    return cssPath(el);
  };

  const shown = (el) => el.checkVisibility({ visibilityProperty: true });
  // File inputs are usually hidden behind a styled "Attach" button, so their wrapper decides.
  const usable = (el) => (el.type === "file" ? shown(el.parentElement) : shown(el));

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
    return { text: clean(el.getAttribute("aria-label")), node: null };
  };

  const LABELISH = "label, legend, [class*=label], [class*=Label], [class*=question], [class*=title]";
  const HELPISH = "[class*=description], [class*=help], [class*=hint], [class*=instruction], small";

  // The closest ancestor that holds this field's controls and no others: its label-like text is
  // the question, the way Lever and Ashby lay out custom questions without <label for>.
  const questionContainer = (members) => {
    const all = (node) => [...node.querySelectorAll(CONTROLS)].filter(usable);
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

  const REQUIRED_MARK = ".required, [class*=required], abbr[title=required]";
  const markedRequired = (node) =>
    !!node && (node.matches(REQUIRED_MARK) || !!node.querySelector(REQUIRED_MARK));

  const helpFor = (members, container, labelNode) => {
    const described = members.map((m) => byIds(m.getAttribute("aria-describedby"))).join(" ");
    if (clean(described)) return clean(described);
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
    // The chip and its label can both match, so labels win and each chip counts once.
    const labels = [...control.querySelectorAll("[class*=multi-value__label]")];
    const multi = labels.length ? labels : [...control.querySelectorAll("[class*=multiValue]")];
    if (multi.length) return multi.map(textOf);
    const single = control.querySelector("[class*=single-value], [class*=singleValue]");
    return single ? textOf(single) : el.value || null;
  };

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
    if (!label || members.length > 1 || buttonWord) {
      const fieldset = members[0].closest("fieldset");
      const onlyOurs =
        fieldset &&
        [...fieldset.querySelectorAll(CONTROLS)].filter(usable).every((c) => members.includes(c));
      const legend = onlyOurs ? fieldset.querySelector("legend") : null;
      const group = members[0].closest("[role=radiogroup], [role=group]");
      const groupLabel =
        (group &&
          (byIds(group.getAttribute("aria-labelledby")) ||
            clean(group.getAttribute("aria-label")))) ||
        "";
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
    });
  };

  const seenGroups = new Set();
  for (const el of document.querySelectorAll(CONTROLS)) {
    const type = (el.getAttribute("type") || "text").toLowerCase();
    if (el.tagName === "INPUT" && SKIPPED_TYPES.has(type)) continue;
    // react-select mirrors each dropdown in an input like this only to block an empty submit.
    if (el.getAttribute("aria-hidden") === "true" && el.tabIndex === -1) continue;
    if (!usable(el)) continue;

    if (el.tagName === "SELECT") {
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
      const name = el.getAttribute("name");
      if (name && seenGroups.has(`${type}:${name}`)) continue;
      if (name) seenGroups.add(`${type}:${name}`);
      const members = name
        ? [...document.querySelectorAll(`input[type=${type}][name=${quote(name)}]`)].filter(usable)
        : [el];
      const exact = name && `input[type=${type}][name=${quote(name)}]`;
      const around = name && attrSelector("name", name);
      // Matching around a UUID is only safe while it finds the same group and nothing more.
      const sameGroup =
        around &&
        document.querySelectorAll(`input[type=${type}]${around}`).length ===
          document.querySelectorAll(exact).length;
      const key =
        name && (members.length > 1 || !el.id)
          ? sameGroup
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

  // Yes/No and other choices drawn as plain buttons, the way Ashby does them.
  const groups = new Set();
  for (const button of document.querySelectorAll("button, [role=radio]")) {
    if (!shown(button) || button.closest("[role=listbox], form[role=search]")) continue;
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
