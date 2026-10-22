import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from "vitest";

import { currentMarks } from "../src/page/highlight";
import { insertNote } from "../src/page/note";
import { load } from "./load";

const JORDAN = { contact: "Jordan Rivera", confirmed: false, onProfile: false };
const sure = { ...JORDAN, confirmed: true };

let click: MockInstance;
beforeEach(() => {
  click = vi.spyOn(HTMLElement.prototype, "click");
});
afterEach(() => {
  expect(click).not.toHaveBeenCalled();
  click.mockRestore();
});

describe("insertNote", () => {
  it("writes the draft into the open Add a note dialog", () => {
    load("linkedin-note-dialog");
    const box = document.querySelector("textarea") as HTMLTextAreaElement;
    const inputs: string[] = [];
    box.addEventListener("input", () => inputs.push(box.value));

    expect(insertNote("Hi Jordan, I'd love to connect.", sure)).toEqual({
      ok: true,
      target: "note",
    });
    expect(box.value).toBe("Hi Jordan, I'd love to connect.");
    expect(inputs).toEqual(["Hi Jordan, I'd love to connect."]);
    expect(currentMarks().map((m) => m.element)).toEqual([box]);
  });

  it("refuses a note longer than the box takes", () => {
    load("linkedin-note-dialog");
    const result = insertNote("x".repeat(301), sure);
    expect(result).toEqual({ ok: false, error: expect.stringContaining("takes 300") });
    expect(document.querySelector("textarea")?.value).toBe("");
  });

  it("refuses when no dialog or message box is open", () => {
    load("linkedin-note-dialog");
    document.querySelector("[role=dialog]")?.remove();
    expect(insertNote("Hi", sure)).toEqual({
      ok: false,
      error: expect.stringContaining("Add a note"),
    });
  });

  it("writes into a message box the user has focused", () => {
    document.body.innerHTML = `
      <div class="msg-overlay-conversation-bubble">
        <h2>Jordan Rivera</h2>
        <div class="msg-form"><div contenteditable="true" aria-label="Write a message…"></div></div>
      </div>`;
    const box = document.querySelector<HTMLElement>("[contenteditable]");
    // jsdom has no layout, so it can't tell an editable div is editable.
    Object.defineProperty(box, "isContentEditable", { value: true });
    box?.focus();
    const longer = "A message can run past the 300 characters a note allows. ".repeat(6);
    expect(insertNote(longer, JORDAN)).toEqual({ ok: true, target: "message" });
    expect(box?.textContent).toBe(longer);
  });

  it("asks first when the dialog doesn't name the contact", () => {
    load("linkedin-note-dialog");
    const box = document.querySelector("textarea") as HTMLTextAreaElement;

    expect(insertNote("Hi Sam", { ...JORDAN, contact: "Sam Okafor" })).toEqual({
      ok: false,
      confirm: true,
      heading: "Add a note to your invitation",
    });
    expect(box.value).toBe("");
    // On the contact's own profile the invitation dialog can only be theirs.
    expect(insertNote("Hi Sam", { ...JORDAN, contact: "Sam Okafor", onProfile: true })).toEqual({
      ok: true,
      target: "note",
    });
  });

  it("never writes into a focused post or comment box outside a dialog", () => {
    load("linkedin-note-dialog");
    document.querySelector("[role=dialog]")?.remove();
    document.body.insertAdjacentHTML(
      "beforeend",
      `<div class="share-box"><textarea aria-label="Start a post"></textarea></div>`,
    );
    const post = document.querySelector<HTMLTextAreaElement>(".share-box textarea");
    post?.focus();

    expect(insertNote("Hi Jordan", sure)).toMatchObject({ ok: false });
    expect(post?.value).toBe("");
  });

  it("won't put one contact's note in another's message bubble on their profile", () => {
    document.body.innerHTML = `
      <div class="msg-overlay-conversation-bubble">
        <h2>Sam Okafor</h2>
        <div class="msg-form"><textarea aria-label="Write a message…"></textarea></div>
      </div>`;
    expect(insertNote("Hi Jordan", { ...JORDAN, onProfile: true })).toEqual({
      ok: false,
      confirm: true,
      heading: "Sam Okafor",
    });
  });

  it("goes by whole names in the conversation's title, not its history", () => {
    document.body.innerHTML = `
      <div class="msg-overlay-conversation-bubble">
        <h2>Joanna Riveras</h2>
        <ul><li>Jordan Rivera: thanks for the intro!</li></ul>
        <div class="msg-form"><textarea aria-label="Write a message…"></textarea></div>
      </div>`;
    expect(insertNote("Hi Ann", { ...JORDAN, contact: "Ann Rivera" })).toMatchObject({
      ok: false,
      confirm: true,
    });
    expect(insertNote("Hi Jordan", JORDAN)).toMatchObject({ ok: false, confirm: true });
    expect(document.querySelector("textarea")?.value).toBe("");

    (document.querySelector("h2") as HTMLElement).textContent = "Jordan Rivera";
    expect(insertNote("Hi Jordan", JORDAN)).toEqual({ ok: true, target: "message" });
  });
});
