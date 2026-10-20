"use client";

import { CheckIcon, XIcon } from "lucide-react";
import Link from "next/link";
import { useRef, useState, type RefObject } from "react";
import { toast } from "sonner";

import { RejectDialog } from "@/components/review/reject-dialog";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetFooter,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import type { OutreachDraft, Recipient } from "@/lib/api/types";
import { formatDateTime } from "@/lib/format";
import { NOTE_LIMIT } from "@/lib/queries/copilot";
import {
  useApproveReviewItem,
  usePendingReviewItemFor,
  useRejectReviewItem,
} from "@/lib/queries/review-items";

import { ChannelBadge, OutreachStatusBadge, headline } from "./badges";

export function OutreachDrawer({
  draft,
  onOpenChange,
  focusAfterDecision,
}: {
  draft: OutreachDraft | null;
  onOpenChange: (open: boolean) => void;
  /** Where focus goes once a decision closes the drawer, since the draft's row is about to go. */
  focusAfterDecision?: RefObject<HTMLElement | null>;
}) {
  const decided = useRef(false);

  return (
    <Sheet open={draft !== null} onOpenChange={onOpenChange}>
      {draft && (
        <SheetContent
          onCloseAutoFocus={(event) => {
            if (!decided.current || !focusAfterDecision?.current) return;
            decided.current = false;
            event.preventDefault();
            focusAfterDecision.current.focus();
          }}
        >
          <SheetHeader>
            <div className="flex flex-wrap gap-2">
              <ChannelBadge channel={draft.channel} />
              <OutreachStatusBadge status={draft.status} />
            </div>
            <SheetTitle>{headline(draft)}</SheetTitle>
            <SheetDescription>Updated {formatDateTime(draft.updated_at)}</SheetDescription>
          </SheetHeader>

          <div>
            <p className="text-muted-foreground mb-1 text-xs font-medium">To</p>
            <RecipientCard recipient={draft.recipient} />
          </div>
          {draft.channel === "email" && (
            <div>
              <p className="text-muted-foreground mb-1 text-xs font-medium">Subject</p>
              <p>{draft.subject ?? <span className="text-muted-foreground">(no subject)</span>}</p>
            </div>
          )}
          <div>
            <p className="text-muted-foreground mb-1 text-xs font-medium">Body</p>
            <div className="bg-muted/50 rounded-lg border p-3 leading-relaxed whitespace-pre-wrap">
              {draft.body}
            </div>
            {draft.channel === "linkedin" && <NoteLength body={draft.body} />}
          </div>
          {draft.channel === "linkedin" && draft.status === "approved" && (
            <p role="note" className="bg-muted/50 rounded-lg border px-3 py-2 text-sm">
              Use the Teky extension to insert this note. Open the Connect dialog (or a message) on
              LinkedIn yourself, insert it from the extension, and press Send yourself.
            </p>
          )}

          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-sm">
            <dt className="text-muted-foreground">Scheduled</dt>
            <dd>{draft.scheduled_for ? formatDateTime(draft.scheduled_for) : "—"}</dd>
            <dt className="text-muted-foreground">Sent</dt>
            <dd>{draft.sent_at ? formatDateTime(draft.sent_at) : "—"}</dd>
            <dt className="text-muted-foreground">Created</dt>
            <dd>{formatDateTime(draft.created_at)}</dd>
            {draft.application_id && (
              <>
                <dt className="text-muted-foreground">Application</dt>
                <dd>
                  <Link
                    href={`/applications/${draft.application_id}`}
                    className="underline underline-offset-3"
                  >
                    View application
                  </Link>
                </dd>
              </>
            )}
          </dl>

          {draft.status === "pending_review" && (
            <DraftDecision
              draft={draft}
              onDecided={() => {
                decided.current = true;
                onOpenChange(false);
              }}
            />
          )}
        </SheetContent>
      )}
    </Sheet>
  );
}

function DraftDecision({ draft, onDecided }: { draft: OutreachDraft; onDecided: () => void }) {
  const pending = usePendingReviewItemFor(draft.id, "outreach");
  const approve = useApproveReviewItem();
  const reject = useRejectReviewItem();
  const [confirming, setConfirming] = useState(false);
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

  const channel = draft.channel === "email" ? "an email" : "a LinkedIn message";
  const { recipient } = draft;
  const address = draft.channel === "email" ? recipient.email : recipient.linkedin_url;

  return (
    <SheetFooter className="flex-row justify-end gap-2">
      <Button variant="outline" onClick={() => setRejecting(true)}>
        <XIcon aria-hidden />
        Reject
      </Button>
      <Button onClick={() => setConfirming(true)}>
        <CheckIcon aria-hidden />
        Approve
      </Button>

      <Dialog open={confirming} onOpenChange={setConfirming}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Approve this outreach?</DialogTitle>
            <DialogDescription>
              Teky will send “{headline(draft)}” as {channel} to {recipient.full_name}
              {recipient.title ? `, ${recipient.title}` : ""} at {recipient.company_name}
              {address ? ` (${address})` : ""}
              {draft.scheduled_for ? ` on ${formatDateTime(draft.scheduled_for)}` : ""}.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button
              autoFocus
              onClick={() => {
                setConfirming(false);
                approve.mutate(
                  { id: item.id },
                  {
                    onSuccess: () => {
                      toast.success("Outreach approved");
                      onDecided();
                    },
                  },
                );
              }}
            >
              Approve
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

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

function NoteLength({ body }: { body: string }) {
  const fits = body.length <= NOTE_LIMIT;
  return (
    <p
      className={
        fits
          ? "text-muted-foreground mt-1 text-xs"
          : "mt-1 text-xs text-amber-800 dark:text-amber-300"
      }
    >
      {body.length}/{NOTE_LIMIT} characters (200 on a free LinkedIn account)
      {fits ? "" : " · too long for a connection note, but fine as a message"}
    </p>
  );
}

function RecipientCard({ recipient }: { recipient: Recipient }) {
  return (
    <div className="text-sm">
      <p className="font-medium">{recipient.full_name}</p>
      <p className="text-muted-foreground">
        {[recipient.title, recipient.company_name].filter(Boolean).join(" · ")}
      </p>
      {(recipient.email || recipient.linkedin_url) && (
        <p className="text-muted-foreground flex flex-wrap gap-x-3">
          {recipient.email && (
            <a href={`mailto:${recipient.email}`} className="hover:underline">
              {recipient.email}
            </a>
          )}
          {recipient.linkedin_url && (
            <a
              href={recipient.linkedin_url}
              target="_blank"
              rel="noreferrer"
              className="hover:underline"
            >
              LinkedIn profile
              <span className="sr-only"> (opens in a new tab)</span>
            </a>
          )}
        </p>
      )}
    </div>
  );
}
