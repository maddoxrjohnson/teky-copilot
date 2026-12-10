import { describe, expect, it } from "vitest";

import type { Application, ApplicationStatus } from "@/lib/api/types";
import { makeApplication } from "@/test/fixtures";

import {
  canEditAnswers,
  canHandOff,
  canPrepare,
  canTailor,
  canTakeBackFromChrome,
  canWithdraw,
} from "./application-actions";

const STATUSES: ApplicationStatus[] = [
  "discovered",
  "matched",
  "tailored",
  "pending_review",
  "approved",
  "submitting",
  "submitted",
  "needs_human",
  "captcha",
  "failed",
  "rejected",
  "withdrawn",
];

function allowed(
  check: (application: Application) => boolean,
  channel: Application["channel"] = "ats",
) {
  return STATUSES.filter((status) => check(makeApplication({ status, channel })));
}

describe("application actions", () => {
  it("match the statuses the API accepts", () => {
    expect(allowed(canTailor)).toEqual(["matched", "pending_review", "needs_human", "captcha"]);
    expect(allowed(canPrepare)).toEqual(["tailored", "pending_review", "needs_human", "captcha"]);
    expect(allowed(canEditAnswers)).toEqual(["pending_review", "needs_human", "captcha"]);
    expect(allowed(canWithdraw)).toEqual(["matched", "submitted", "needs_human", "captcha"]);
    expect(allowed(canHandOff)).toEqual(["needs_human", "captcha"]);
  });

  it("only prepare or hand off forms Teky fills in", () => {
    expect(allowed(canPrepare, "copilot")).toEqual([]);
    expect(allowed(canHandOff, "copilot")).toEqual([]);
  });

  it("never prepares a form only the user's Chrome can fill", () => {
    const stuck = makeApplication({ status: "needs_human", chrome_only: true });
    expect(canPrepare(stuck)).toBe(false);
  });

  it("doesn't hand off a form that already went in", () => {
    const sent = makeApplication({ status: "needs_human", submitted_at: "2026-10-20T12:00:00Z" });
    expect(canHandOff(sent)).toBe(false);
  });

  it("hands off a clicked form only while a CAPTCHA holds it", () => {
    const clicked = makeApplication({ status: "captcha", applied_at: "2026-10-20T12:00:00Z" });
    expect(canHandOff(clicked)).toBe(false);
    expect(canHandOff({ ...clicked, captcha_held: true })).toBe(true);
  });

  it("takes a form back from Chrome after Teky's click into a CAPTCHA that held it", () => {
    const inChrome = {
      status: "approved",
      channel: "copilot",
      sent_to_chrome: true,
      applied_at: "2026-10-20T12:00:00Z",
    } as const;
    expect(canTakeBackFromChrome(makeApplication({ ...inChrome, captcha_held: true }))).toBe(true);
    expect(canTakeBackFromChrome(makeApplication(inChrome))).toBe(false);
  });

  it("doesn't take back a form only the user's Chrome can fill", () => {
    const inChrome = makeApplication({
      status: "approved",
      channel: "copilot",
      sent_to_chrome: true,
      chrome_only: true,
    });
    expect(canTakeBackFromChrome(inChrome)).toBe(false);
  });
});
