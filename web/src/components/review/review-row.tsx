"use client";

import { CheckIcon, ExternalLinkIcon, XIcon } from "lucide-react";
import Link from "next/link";
import { useId, type Ref } from "react";

import { Button } from "@/components/ui/button";
import type { ReviewItem } from "@/lib/api/types";
import { formatDateTime, timeAgo } from "@/lib/format";
import { cn } from "@/lib/utils";

import { ReviewSubject } from "./review-subject";

export function hrefFor(item: ReviewItem) {
  return item.kind === "outreach"
    ? `/outreach?draft=${item.subject_id}`
    : `/applications/${item.subject_id}`;
}

/**
 * Why the queue won't approve this item in one keystroke, or null if it can. Stuck items need a
 * look in the workspace, and the backend refuses deleted subjects and applications without a
 * tailored resume.
 */
export function approvalBlocker(item: ReviewItem) {
  if (item.kind === "needs_human") return "Teky got stuck here. Open it to sort it out.";
  if (!item.subject) return "There's nothing left to approve.";
  if (item.subject.type === "application" && !item.subject.resume_version_id) {
    return "Needs a tailored resume before approval.";
  }
  // Answers Teky wasn't sure of, like essay drafts, are read on the form before approval.
  if (item.subject.type === "application" && item.subject.form?.to_check) {
    return "Teky filled in answers it wasn't sure of. Open it to check them.";
  }
  // The server refuses these without an acknowledgement, which only the drawer asks for.
  if (item.subject.type === "outreach") return item.subject.approval_blocker;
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
  const blocker = approvalBlocker(item);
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
        {blocker && (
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
