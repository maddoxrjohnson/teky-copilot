"use client";

import { CheckIcon, TriangleAlertIcon, XIcon } from "lucide-react";
import Link from "next/link";
import { useRef, useState, type RefObject } from "react";
import { toast } from "sonner";

import { RejectDialog } from "@/components/review/reject-dialog";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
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
import type { OutreachDraft, OutreachStatus, Recipient } from "@/lib/api/types";
import { formatDateTime } from "@/lib/format";
import { NOTE_LIMIT } from "@/lib/queries/copilot";
import { useEditOutreachDraft, useOutreachThread } from "@/lib/queries/outreach-drafts";
import { useAppSettings } from "@/lib/queries/settings";
import {
  useApproveReviewItem,
  usePendingReviewItemFor,
  useRejectReviewItem,
} from "@/lib/queries/review-items";

import { ChannelBadge, OutreachStatusBadge, headline, kindLabels } from "./badges";

// The backend only lets a draft change while it waits for review.
const EDITABLE: OutreachStatus[] = ["draft", "pending_review"];
// What the drafting check holds an email to.
const EMAIL_WORDS = 150;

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
            <SheetDescription>
              {draft.kind ? `${kindLabels[draft.kind]} · ` : ""}Updated{" "}
              {formatDateTime(draft.updated_at)}
            </SheetDescription>
          </SheetHeader>

          <div>
            <p className="text-muted-foreground mb-1 text-xs font-medium">To</p>
            <RecipientCard recipient={draft.recipient} />
            <SendsTo draft={draft} />
          </div>
          {EDITABLE.includes(draft.status) ? (
            <DraftEditor key={`${draft.id}:${draft.updated_at}`} draft={draft} />
          ) : (
            <>
              {draft.channel === "email" && (
                <div>
                  <p className="text-muted-foreground mb-1 text-xs font-medium">Subject</p>
                  <p>
                    {draft.subject ?? <span className="text-muted-foreground">(no subject)</span>}
                  </p>
                </div>
              )}
              <div>
                <p className="text-muted-foreground mb-1 text-xs font-medium">Body</p>
                <div className="bg-muted/50 rounded-lg border p-3 leading-relaxed whitespace-pre-wrap">
                  {draft.body}
                </div>
                <Length draft={draft} body={draft.body} />
              </div>
            </>
          )}
          <Violations violations={draft.violations} />
          {draft.failure_reason && (
            <p
              role="status"
              className="rounded-lg border border-orange-500/40 bg-orange-500/10 px-3 py-2 text-sm text-orange-900 dark:text-orange-200"
            >
              {draft.failure_reason}
            </p>
          )}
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
            {draft.follow_up_of_id && (
              <>
                <dt className="text-muted-foreground">Follows up</dt>
                <dd>
                  <Link
                    href={`/outreach?status=all&draft=${draft.follow_up_of_id}`}
                    className="underline underline-offset-3"
                  >
                    the first email
                  </Link>
                </dd>
              </>
            )}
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

          {draft.channel === "email" && <ThreadPanel draft={draft} />}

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

      <Dialog open={confirming} onOpenChange={setConfirming}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Approve this outreach?</DialogTitle>
            <DialogDescription>
              {draft.channel === "email" ? (
                <>
                  Teky will send “{headline(draft)}” from your Gmail to {who}
                  {draft.to_email ? ` (${draft.to_email})` : ""}
                  {draft.scheduled_for ? ` on ${formatDateTime(draft.scheduled_for)}` : ""}.
                </>
              ) : (
                <>
                  This marks the note to {who} ready for the extension. You insert it on LinkedIn
                  and press Send yourself.
                </>
              )}
            </DialogDescription>
          </DialogHeader>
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
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button
              autoFocus={!warnings}
              disabled={warnings && !acknowledged}
              onClick={() => {
                setConfirming(false);
                approve.mutate(
                  { id: item.id, acknowledgeWarnings: warnings },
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

/** The contact's address changed since the draft took it, so saving would pick up the new one. */
function addressMoved(draft: OutreachDraft) {
  // A follow-up stays on the thread's address, so saving it changes nothing.
  if (draft.channel !== "email" || draft.kind === "follow_up_email") return false;
  return (draft.to_email ?? "").toLowerCase() !== (draft.recipient.email ?? "").toLowerCase();
}

function SendsTo({ draft }: { draft: OutreachDraft }) {
  if (draft.channel !== "email") return null;
  const current = draft.recipient.email;
  const moved = addressMoved(draft);
  return (
    <p className="mt-1 text-sm">
      <span className="text-muted-foreground">Sends to </span>
      {draft.to_email ?? <span className="text-muted-foreground">no address</span>}
      {moved && EDITABLE.includes(draft.status) && (
        <span className="block text-xs text-amber-800 dark:text-amber-300">
          {current
            ? `The contact’s address is now ${current}. Save the draft to send there instead.`
            : "The contact no longer has an address, so this can’t be sent."}
        </span>
      )}
    </p>
  );
}

function DraftEditor({ draft }: { draft: OutreachDraft }) {
  const [subject, setSubject] = useState(draft.subject ?? "");
  const [body, setBody] = useState(draft.body);
  const edit = useEditOutreachDraft(draft.id);
  // A follow-up keeps the thread's subject, or Gmail would start a new thread.
  const fixedSubject = draft.kind === "follow_up_email";
  const moved = addressMoved(draft);
  const changed = subject !== (draft.subject ?? "") || body !== draft.body || moved;

  return (
    <form
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        edit.mutate({
          ...(subject !== (draft.subject ?? "") && { subject }),
          ...(body !== draft.body && { body }),
          // An unchanged body still saves, which picks up the contact's new address.
          ...(moved && body === draft.body && { body }),
        });
      }}
    >
      {draft.channel === "email" && (
        <div className="space-y-1">
          <Label htmlFor={`subject-${draft.id}`}>Subject</Label>
          <Input
            id={`subject-${draft.id}`}
            value={subject}
            maxLength={500}
            readOnly={fixedSubject}
            onChange={(event) => setSubject(event.target.value)}
          />
          {fixedSubject && (
            <p className="text-muted-foreground text-xs">
              A follow-up keeps the first email’s subject so it stays in the same thread.
            </p>
          )}
        </div>
      )}
      <div className="space-y-1">
        <Label htmlFor={`body-${draft.id}`}>Body</Label>
        <Textarea
          id={`body-${draft.id}`}
          value={body}
          rows={10}
          onChange={(event) => setBody(event.target.value)}
          className="leading-relaxed"
        />
        <Length draft={draft} body={body} />
      </div>
      <div className="flex justify-end gap-2">
        {changed && (
          <Button
            type="button"
            variant="ghost"
            onClick={() => {
              setSubject(draft.subject ?? "");
              setBody(draft.body);
            }}
          >
            Undo changes
          </Button>
        )}
        <Button
          type="submit"
          variant="outline"
          disabled={!changed || !body.trim() || edit.isPending}
        >
          {edit.isPending ? "Saving…" : "Save and recheck"}
        </Button>
      </div>
    </form>
  );
}

function wordCount(text: string) {
  return text.split(/\s+/).filter(Boolean).length;
}

/** Live length against the limit the check holds this kind of message to. */
function Length({ draft, body }: { draft: OutreachDraft; body: string }) {
  const settings = useAppSettings();
  let text: string;
  let over: boolean;
  if (draft.kind === "linkedin_connection_note") {
    // The same limit the backend check uses: the preference, which may be under LinkedIn's.
    const limit = Math.min(
      settings.data?.outreach?.connection_note_chars ?? NOTE_LIMIT,
      NOTE_LIMIT,
    );
    over = body.length > limit;
    text = `${body.length}/${limit} characters`;
    if (over) text += " · too long for a connection note";
  } else if (draft.channel === "linkedin") {
    over = body.length > NOTE_LIMIT;
    text = `${body.length}/${NOTE_LIMIT} characters`;
    if (over) text += " · too long for a connection note, but fine as a message";
  } else {
    const words = wordCount(body);
    over = words > EMAIL_WORDS;
    text = `${words}/${EMAIL_WORDS} words · ${body.length} characters`;
    if (over) text += " · too long for a cold email";
  }
  return (
    <p
      aria-live="polite"
      className={
        over
          ? "mt-1 text-xs text-amber-800 dark:text-amber-300"
          : "text-muted-foreground mt-1 text-xs"
      }
    >
      {text}
    </p>
  );
}

function Violations({ violations }: { violations: string[] }) {
  if (!violations.length) return null;
  return (
    <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm">
      <p className="mb-1 flex items-center gap-1.5 font-medium text-amber-900 dark:text-amber-200">
        <TriangleAlertIcon className="size-4" aria-hidden />
        Fix before approving
      </p>
      <ul aria-label="Check results" className="list-disc space-y-0.5 pl-5">
        {violations.map((violation) => (
          <li key={violation}>{violation}</li>
        ))}
      </ul>
    </div>
  );
}

function ThreadPanel({ draft }: { draft: OutreachDraft }) {
  const thread = useOutreachThread(draft.id);
  if (!thread.data) return null;
  const { send_blocker: blocker, follow_up: followUp } = thread.data;
  const unsent = ["pending_review", "approved", "scheduled"].includes(draft.status);
  const sent = thread.data.sent_at !== null;

  return (
    <div className="space-y-2">
      {blocker && unsent && (
        <p
          role="alert"
          className="rounded-lg border border-orange-500/40 bg-orange-500/10 px-3 py-2 text-sm text-orange-900 dark:text-orange-200"
        >
          Can’t send yet: {blocker}.
        </p>
      )}
      {sent && (
        <section aria-label="Thread">
          <p className="text-muted-foreground mb-1 text-xs font-medium">Thread</p>
          <ul className="space-y-1 text-sm">
            <li>Sent {formatDateTime(thread.data.sent_at!)}</li>
            {thread.data.replied_at && <li>Replied {formatDateTime(thread.data.replied_at)}</li>}
            {thread.data.bounced_at && (
              <li className="text-destructive">Bounced {formatDateTime(thread.data.bounced_at)}</li>
            )}
            {!thread.data.replied_at && !thread.data.bounced_at && (
              <li className="text-muted-foreground">
                No reply yet
                {thread.data.thread_checked_at
                  ? ` (checked ${formatDateTime(thread.data.thread_checked_at)})`
                  : ""}
              </li>
            )}
            {followUp && (
              <li className="flex items-center gap-2">
                Follow-up drafted
                <OutreachStatusBadge status={followUp.status} />
                <Link
                  href={`/outreach?status=all&draft=${followUp.id}`}
                  className="underline underline-offset-3"
                >
                  Open
                </Link>
              </li>
            )}
          </ul>
        </section>
      )}
    </div>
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
