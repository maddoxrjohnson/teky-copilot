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
