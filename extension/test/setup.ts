import { afterEach } from "vitest";

import { clearHighlights } from "../src/page/highlight";

// jsdom has no DataTransfer and only takes a real FileList for input.files.
class FakeDataTransfer {
  private readonly list: File[] = [];
  readonly items = { add: (file: File) => this.list.push(file) };
  get files() {
    return this.list as unknown as FileList;
  }
}
globalThis.DataTransfer ??= FakeDataTransfer as unknown as typeof DataTransfer;

const assigned = new WeakMap<HTMLInputElement, FileList>();
const native = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "files");
Object.defineProperty(HTMLInputElement.prototype, "files", {
  configurable: true,
  get(this: HTMLInputElement) {
    return assigned.get(this) ?? native?.get?.call(this);
  },
  set(this: HTMLInputElement, files: FileList) {
    assigned.set(this, files);
  },
});

afterEach(() => {
  clearHighlights();
  document.body.innerHTML = "";
});
