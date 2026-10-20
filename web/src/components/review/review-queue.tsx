"use client";

import { useQueryClient } from "@tanstack/react-query";
import { CircleCheckBigIcon } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useMemo, useState } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import type { Application, ReviewItem, ReviewKind } from "@/lib/api/types";
import { queryKeys } from "@/lib/queries/keys";
import {
  PENDING_REVIEW,
  useApproveReviewItem,
  useRejectReviewItem,
  useReviewItems,
} from "@/lib/queries/review-items";

import { RejectDialog } from "./reject-dialog";
import { approvalBlocker, hrefFor, ReviewRow } from "./review-row";
import { useQueueKeyboard } from "./use-queue-keyboard";

const GROUPS: { kind: ReviewKind; title: string; hint: string; noun: string }[] = [
  {
    kind: "application",
    title: "Applications",
    hint: "Tailored and ready to submit.",
    noun: "this application",
  },
  {
    kind: "needs_human",
    title: "Needs a human",
    hint: "Teky got stuck and needs you to step in.",
    noun: "this application",
  },
  { kind: "outreach", title: "Outreach", hint: "Messages waiting to go out.", noun: "this draft" },
];

/**
 * The queue is built for speed: approving here takes one keystroke on a focused row, with no
 * confirm step. The workspace and outreach drawer, where you land with less context, confirm.
 */
export function ReviewQueue() {
  const router = useRouter();
  const queryClient = useQueryClient();
  const { data, isPending, isError, error, refetch } = useReviewItems(PENDING_REVIEW);
  const approve = useApproveReviewItem();
  const reject = useRejectReviewItem();
  const [rejecting, setRejecting] = useState<ReviewItem | null>(null);

  const groups = useMemo(() => {
    const items = [...(data?.items ?? [])].sort((a, b) => a.created_at.localeCompare(b.created_at));
    return GROUPS.map((group) => ({ ...group, items: items.filter((i) => i.kind === group.kind) }));
  }, [data]);
  const ordered = useMemo(() => groups.flatMap((g) => g.items), [groups]);

  const keyboard = useQueueKeyboard({
    ordered,
    paused: rejecting !== null,
    onApprove: approveItem,
    onReject: setRejecting,
    onOpen: (item) => router.push(hrefFor(item)),
  });

  function approveItem(item: ReviewItem) {
    if (approve.isPending && approve.variables?.id === item.id) return;
    const application = queryClient.getQueryData<Application>(
      queryKeys.applications.detail(item.subject_id),
    );
    const blocker = approvalBlocker(item, application);
    if (blocker) {
      toast.info(blocker);
      return;
    }
    keyboard.followDecision(item.id);
    approve.mutate({ id: item.id }, { onSuccess: () => toast.success("Approved") });
  }

  function rejectItem(item: ReviewItem, notes: string) {
    keyboard.followDecision(item.id);
    reject.mutate({ id: item.id, notes }, { onSuccess: () => toast.success("Rejected") });
  }

  if (isPending) return <QueueSkeleton />;
  if (isError) {
    return <ErrorState title="Couldn’t load the review queue." error={error} onRetry={refetch} />;
  }
  if (!ordered.length) return <EmptyQueue />;

  return (
    <div className="space-y-8">
      <p className="text-muted-foreground hidden text-xs md:block" aria-hidden>
        <Kbd>j</Kbd> <Kbd>k</Kbd> move · <Kbd>a</Kbd> approve · <Kbd>r</Kbd> reject · <Kbd>o</Kbd>{" "}
        open
      </p>

      {groups.map(
        (group) =>
          group.items.length > 0 && (
            <section key={group.kind} aria-labelledby={`group-${group.kind}`} className="space-y-3">
              <div className="flex items-baseline gap-2">
                <h2 id={`group-${group.kind}`} className="text-sm font-semibold">
                  {group.title}
                </h2>
                <span className="text-muted-foreground text-xs">
                  {group.items.length} · {group.hint}
                </span>
              </div>
              <ul className="divide-y rounded-lg border">
                {group.items.map((item) => (
                  <li key={item.id}>
                    <ReviewRow
                      item={item}
                      label={group.title}
                      isSelected={item.id === keyboard.selected?.id}
                      approving={approve.isPending && approve.variables?.id === item.id}
                      rowProps={keyboard.rowProps(item)}
                      onApprove={() => approveItem(item)}
                      onReject={() => setRejecting(item)}
                    />
                  </li>
                ))}
              </ul>
            </section>
          ),
      )}

      <RejectDialog
        open={rejecting !== null}
        onOpenChange={(open) => !open && setRejecting(null)}
        // Radix would return focus to the trigger, which may be the row that just left.
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          keyboard.focusSelected();
        }}
        subject={GROUPS.find((g) => g.kind === rejecting?.kind)?.noun ?? "this item"}
        onReject={(notes) => rejecting && rejectItem(rejecting, notes)}
      />
    </div>
  );
}

function Kbd({ children }: { children: string }) {
  return <kbd className="bg-muted rounded px-1.5 py-0.5 font-mono text-[11px]">{children}</kbd>;
}

function EmptyQueue() {
  return (
    <div className="flex flex-col items-center gap-3 rounded-lg border border-dashed p-10 text-center">
      <CircleCheckBigIcon className="size-8 text-emerald-600 dark:text-emerald-400" aria-hidden />
      <div className="space-y-1">
        <p className="font-medium">You’re all caught up</p>
        <p className="text-muted-foreground text-sm">
          Applications and drafts land here when Teky needs your sign-off.
        </p>
      </div>
      <Badge variant="outline" asChild>
        <Link href="/jobs">Browse jobs</Link>
      </Badge>
    </div>
  );
}

function QueueSkeleton() {
  return (
    <div className="space-y-3" aria-busy="true" aria-label="Loading review queue">
      {[0, 1, 2].map((i) => (
        <Skeleton key={i} className="h-20 w-full rounded-lg" />
      ))}
    </div>
  );
}
