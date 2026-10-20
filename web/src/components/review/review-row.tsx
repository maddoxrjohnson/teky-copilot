"use client";

import { CheckIcon, ExternalLinkIcon, XIcon } from "lucide-react";
import Link from "next/link";
import { useId, type Ref } from "react";

import { Button } from "@/components/ui/button";
import type { Application, ReviewItem } from "@/lib/api/types";
import { formatDateTime, timeAgo } from "@/lib/format";
import { useApplication } from "@/lib/queries/applications";
import { cn } from "@/lib/utils";

import { ReviewSubject } from "./review-subject";

export function hrefFor(item: ReviewItem) {
  return item.kind === "outreach"
    ? `/outreach?draft=${item.subject_id}`
    : `/applications/${item.subject_id}`;
}

/**
 * Why the queue won't approve this item in one keystroke, or null if it can. Stuck items need a
 * look in the workspace, and the backend refuses applications without a tailored resume.
 */
export function approvalBlocker(item: ReviewItem, application: Application | undefined) {
  if (item.kind === "needs_human") return "Teky got stuck here. Open it to sort it out.";
  if (item.kind === "application") {
    if (!application) return "Still loading this application.";
    if (!application.resume_version_id) return "Needs a tailored resume before approval.";
  }
  return null;
}

export function ReviewRow({
  item,
  label,
  isSelected,
  approving,
  rowProps,
  onApprove,
  onReject,
}: {
  item: ReviewItem;
  label: string;
  isSelected: boolean;
  approving: boolean;
  rowProps: { ref: Ref<HTMLElement>; tabIndex: number; onFocus: () => void };
  onApprove: () => void;
  onReject: () => void;
}) {
  const application = useApplication(item.subject_id, { enabled: item.kind !== "outreach" });
  const blocker = approvalBlocker(item, application.data);
  const blockerId = useId();
  const stuck = item.kind === "needs_human";

  return (
    <article
      {...rowProps}
      aria-label={`${label} review, waiting since ${formatDateTime(item.created_at)}`}
      aria-keyshortcuts={stuck ? "r o" : "a r o"}
      data-selected={isSelected || undefined}
      className={cn(
        "flex flex-col gap-3 p-4 outline-none sm:flex-row sm:items-center",
        "focus-visible:ring-ring/50 focus-visible:ring-3 focus-visible:ring-inset",
        isSelected && "bg-muted/50",
      )}
    >
      <div className="min-w-0 flex-1 space-y-2">
        <ReviewSubject item={item} />
        {item.reason && (
          <p className="text-sm text-orange-800 dark:text-orange-300">{item.reason}</p>
        )}
        {blocker && !application.isPending && (
          <p id={blockerId} className="text-muted-foreground text-xs">
            {blocker}
          </p>
        )}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <time
          dateTime={item.created_at}
          title={formatDateTime(item.created_at)}
          className="text-muted-foreground mr-2 text-xs whitespace-nowrap"
        >
          {timeAgo(item.created_at)}
        </time>
        <Button variant={stuck ? "default" : "ghost"} size="sm" asChild>
          <Link href={hrefFor(item)} aria-keyshortcuts="o">
            <ExternalLinkIcon aria-hidden />
            Open
          </Link>
        </Button>
        <Button variant="outline" size="sm" onClick={onReject} aria-keyshortcuts="r">
          <XIcon aria-hidden />
          Reject
        </Button>
        {!stuck && (
          <Button
            size="sm"
            onClick={onApprove}
            disabled={blocker !== null || approving}
            aria-describedby={blocker ? blockerId : undefined}
            aria-keyshortcuts="a"
          >
            <CheckIcon aria-hidden />
            {approving ? "Approving…" : "Approve"}
          </Button>
        )}
      </div>
    </article>
  );
}
