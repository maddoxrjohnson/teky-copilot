"use client";

import { CheckIcon, XIcon } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { ConfirmDialog } from "@/components/confirm-dialog";
import { RejectDialog } from "@/components/review/reject-dialog";
import { Button } from "@/components/ui/button";
import { SheetFooter } from "@/components/ui/sheet";
import type { OutreachDraft } from "@/lib/api/types";
import { formatDateTime } from "@/lib/format";
import {
  useApproveReviewItem,
  usePendingReviewItemFor,
  useRejectReviewItem,
} from "@/lib/queries/review-items";

import { headline } from "./badges";

export function DraftDecision({
  draft,
  onDecided,
}: {
  draft: OutreachDraft;
  onDecided: () => void;
}) {
  const pending = usePendingReviewItemFor(draft.id, "outreach");
  const approve = useApproveReviewItem();
  const reject = useRejectReviewItem();
  const [confirming, setConfirming] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const [rejecting, setRejecting] = useState(false);

  // The decision drops the item from the pending list straight away, so check this before the
  // lookup or the footer would flash "not found" while the request is in flight.
  if (approve.isPending || reject.isPending) {
    return (
      <SheetFooter role="status" className="text-muted-foreground sm:justify-start">
        {approve.isPending ? "Approving…" : "Rejecting…"}
      </SheetFooter>
    );
  }
  if (pending.isPending) {
    return <SheetFooter className="text-muted-foreground">Looking up review…</SheetFooter>;
  }
  const { item } = pending;
  if (!item) {
    return (
      <SheetFooter className="text-muted-foreground sm:justify-start">
        No pending review item was found for this draft, so it can’t be decided here.
      </SheetFooter>
    );
  }

  const { recipient } = draft;
  const who = `${recipient.full_name}${recipient.title ? `, ${recipient.title}` : ""} at ${recipient.company_name}`;
  // The backend refuses to approve these without an explicit acknowledgement.
  const warnings =
    draft.channel === "email" &&
    (draft.violations.length > 0 || recipient.email_status === "unverified");

  return (
    <SheetFooter className="flex-row justify-end gap-2">
      <Button variant="outline" onClick={() => setRejecting(true)}>
        <XIcon aria-hidden />
        Reject
      </Button>
      <Button
        onClick={() => {
          setAcknowledged(false);
          setConfirming(true);
        }}
      >
        <CheckIcon aria-hidden />
        Approve
      </Button>

      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title="Approve this outreach?"
        description={
          draft.channel === "email" ? (
            <>
              Teky will send “{headline(draft)}” from your Gmail to {who}
              {draft.to_email ? ` (${draft.to_email})` : ""}
              {draft.scheduled_for ? ` on ${formatDateTime(draft.scheduled_for)}` : ""}.
            </>
          ) : (
            <>
              This marks the note to {who} ready for the extension. You insert it on LinkedIn and
              press Send yourself.
            </>
          )
        }
        confirmLabel="Approve"
        focusCancel={warnings}
        disabled={warnings && !acknowledged}
        onConfirm={() =>
          approve.mutate(
            { id: item.id, acknowledgeWarnings: warnings },
            {
              onSuccess: () => {
                toast.success("Outreach approved");
                onDecided();
              },
            },
          )
        }
      >
        {warnings && (
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-0.5"
              checked={acknowledged}
              onChange={(event) => setAcknowledged(event.target.checked)}
            />
            <span>
              {draft.violations.length > 0
                ? "The check flagged claims in this draft. I’ve read them and it’s accurate."
                : "The address is an unverified guess. Send to it anyway."}
            </span>
          </label>
        )}
      </ConfirmDialog>

      <RejectDialog
        open={rejecting}
        onOpenChange={setRejecting}
        subject="this draft"
        onReject={(notes) =>
          reject.mutate(
            { id: item.id, notes },
            {
              onSuccess: () => {
                toast.success("Outreach rejected");
                onDecided();
              },
            },
          )
        }
      />
    </SheetFooter>
  );
}
