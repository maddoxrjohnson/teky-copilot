import type { OutreachDraft, OutreachStatus } from "@/lib/api/types";

// The backend only lets a draft change while it waits for review.
export const EDITABLE: OutreachStatus[] = ["draft", "pending_review"];

/** The contact's address changed since the draft took it, so saving would pick up the new one. */
export function addressMoved(draft: OutreachDraft) {
  // A follow-up stays on the thread's address, so saving it changes nothing.
  if (draft.channel !== "email" || draft.kind === "follow_up_email") return false;
  return (draft.to_email ?? "").toLowerCase() !== (draft.recipient.email ?? "").toLowerCase();
}
