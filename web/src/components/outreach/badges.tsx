import { MessageSquareIcon, MailIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import type { OutreachDraft, OutreachStatus } from "@/lib/api/types";

export function ChannelBadge({ channel }: { channel: OutreachDraft["channel"] }) {
  return channel === "email" ? (
    <Badge variant="outline">
      <MailIcon aria-hidden data-icon="inline-start" />
      Email
    </Badge>
  ) : (
    <Badge variant="outline" className="border-sky-500/40 text-sky-700 dark:text-sky-400">
      <MessageSquareIcon aria-hidden data-icon="inline-start" />
      LinkedIn
    </Badge>
  );
}

export const statusLabels: Record<OutreachStatus, string> = {
  draft: "Draft",
  pending_review: "Pending review",
  approved: "Approved",
  scheduled: "Scheduled",
  sent: "Sent",
  rejected: "Rejected",
  failed: "Failed",
};

export function OutreachStatusBadge({ status }: { status: OutreachStatus }) {
  const variant =
    status === "pending_review"
      ? "default"
      : status === "rejected" || status === "failed"
        ? "destructive"
        : "secondary";
  return <Badge variant={variant}>{statusLabels[status]}</Badge>;
}

export function headline(draft: Pick<OutreachDraft, "subject" | "channel">) {
  if (draft.subject) return draft.subject;
  return draft.channel === "linkedin" ? "LinkedIn message" : "(no subject)";
}
