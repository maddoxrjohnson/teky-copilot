import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { extractFields, findScope } from "../src/page/extract";

export const read = (path: string) => readFileSync(resolve(import.meta.dirname, path), "utf8");

export function load(name: string) {
  document.body.innerHTML = read(`fixtures/${name}.html`);
}

export function scan() {
  const root = findScope();
  if (!root) throw new Error("no form or dialog is open");
  return extractFields(root);
}

// jsdom doesn't parse declarative shadow DOM, so each <template shadowrootmode> becomes the
// open shadow root it stands for, innermost ones included.
function attachTemplates(scope: ParentNode) {
  for (const template of scope.querySelectorAll<HTMLTemplateElement>("template[shadowrootmode]")) {
    const host = template.parentElement;
    if (!host || host.shadowRoot) continue;
    const root = host.attachShadow({ mode: "open" });
    root.append(template.content);
    template.remove();
    attachTemplates(root);
  }
}

export function loadShadow(name: string) {
  load(name);
  attachTemplates(document.body);
}
