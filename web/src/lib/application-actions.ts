import type { Application, ApplicationStatus } from "@/lib/api/types";

// Which actions the API accepts from which statuses, so the buttons only offer what will work.

/** Waiting on the user to finish by hand; captcha is a submit a CAPTCHA stopped. */
export const WITH_A_PERSON: readonly ApplicationStatus[] = ["needs_human", "captcha"];

/** POST /tailor */
export const TAILORABLE: readonly ApplicationStatus[] = [
  "matched",
  "pending_review",
  "needs_human",
  "captcha",
];

/** POST /prepare, which fills the form in again without submitting it. */
export const PREPARABLE: readonly ApplicationStatus[] = [
  "tailored",
  "pending_review",
  "needs_human",
  "captcha",
];

/** PATCH /answers */
export const ANSWERS_EDITABLE: readonly ApplicationStatus[] = [
  "pending_review",
  "needs_human",
  "captcha",
];

/** POST /withdraw */
export const WITHDRAWABLE: readonly ApplicationStatus[] = [
  "matched",
  "needs_human",
  "captcha",
  "submitted",
];

export function canTailor(application: Application) {
  return TAILORABLE.includes(application.status);
}

export function canPrepare(application: Application) {
  return (
    application.channel === "ats" &&
    !application.chrome_only &&
    PREPARABLE.includes(application.status)
  );
}

export function canEditAnswers(application: Application) {
  return ANSWERS_EDITABLE.includes(application.status);
}

export function canWithdraw(application: Application) {
  return WITHDRAWABLE.includes(application.status);
}

/**
 * A stuck ATS form the user can finish by hand, say past a CAPTCHA Teky won't solve. The API
 * also wants a prepared form to open, which the caller checks.
 */
export function canHandOff(application: Application) {
  return (
    application.channel === "ats" &&
    WITH_A_PERSON.includes(application.status) &&
    application.submitted_at === null &&
    (application.applied_at === null || application.captcha_held)
  );
}

/** DELETE /chrome: a form sent to the extension that it hasn't submitted. */
export function canTakeBackFromChrome(application: Application) {
  return (
    application.sent_to_chrome &&
    !application.chrome_only &&
    application.channel === "copilot" &&
    application.status === "approved" &&
    application.submitted_at === null &&
    // Teky's own click into a CAPTCHA that held the form isn't a sign Chrome sent it.
    (application.applied_at === null || application.captcha_held)
  );
}
