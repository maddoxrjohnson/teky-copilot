import { describe, expect, it } from "vitest";

import type { Application, ApplicationStatus } from "@/lib/api/types";
import { makeApplication } from "@/test/fixtures";

import {
  canEditAnswers,
  canHandOff,
  canPrepare,
  canTailor,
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
    expect(allowed(canTailor)).toEqual(["matched", "pending_review", "needs_human"]);
    expect(allowed(canPrepare)).toEqual(["tailored", "pending_review", "needs_human"]);
    expect(allowed(canEditAnswers)).toEqual(["pending_review", "needs_human"]);
    expect(allowed(canWithdraw)).toEqual(["matched", "submitted", "needs_human"]);
    expect(allowed(canHandOff)).toEqual(["needs_human"]);
  });

  it("only prepare or hand off forms Teky fills in", () => {
    expect(allowed(canPrepare, "copilot")).toEqual([]);
    expect(allowed(canHandOff, "copilot")).toEqual([]);
  });

  it("doesn't hand off a form that already went in", () => {
    const sent = makeApplication({ status: "needs_human", submitted_at: "2026-10-20T12:00:00Z" });
    expect(canHandOff(sent)).toBe(false);
  });
});
