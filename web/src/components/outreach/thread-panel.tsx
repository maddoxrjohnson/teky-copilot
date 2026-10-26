"use client";

import Link from "next/link";

import type { OutreachDraft } from "@/lib/api/types";
import { formatDateTime } from "@/lib/format";
import { useOutreachThread } from "@/lib/queries/outreach-drafts";

import { OutreachStatusBadge } from "./badges";

export function ThreadPanel({ draft }: { draft: OutreachDraft }) {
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
