"use client";

import { TriangleAlertIcon } from "lucide-react";
import Link from "next/link";
import { useRef, type RefObject } from "react";

import { ExternalLink } from "@/components/external-link";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import type { OutreachDraft, Recipient } from "@/lib/api/types";
import { formatDateTime } from "@/lib/format";

import { ChannelBadge, OutreachStatusBadge, headline, kindLabels } from "./badges";
import { DraftEditor, Length } from "./draft-editor";
import { EDITABLE, addressMoved } from "./draft-rules";
import { DraftDecision } from "./outreach-decision";
import { ThreadPanel } from "./thread-panel";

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
            <ExternalLink href={recipient.linkedin_url} className="hover:underline">
              LinkedIn profile
            </ExternalLink>
          )}
        </p>
      )}
    </div>
  );
}
