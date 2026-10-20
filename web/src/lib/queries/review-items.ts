import { useMutation, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { Page, QueryOf, ReviewItem, ReviewKind, ReviewStatus } from "@/lib/api/types";

import { queryKeys } from "./keys";

type ReviewItemsQuery = QueryOf<"/api/review-items">;

/**
 * The one pending list the queue, workspace and outreach drawer all read, so a decision made in
 * one shows up in the others without a refetch. The endpoint caps a page at 200 and can't filter
 * by subject, so a longer queue would hide items from the per-subject lookup.
 */
export const PENDING_REVIEW = { status: "pending", limit: 200 } as const;

export function useReviewItems(query: ReviewItemsQuery = {}) {
  return useQuery({
    queryKey: queryKeys.reviewItems.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/review-items", { params: { query }, signal })),
  });
}

/** The pending review item for an application or outreach draft, if there is one. */
export function usePendingReviewItemFor(subjectId: string, kind?: ReviewKind) {
  const query = useReviewItems(PENDING_REVIEW);
  const item = query.data?.items.find(
    (review) => review.subject_id === subjectId && (kind === undefined || review.kind === kind),
  );
  return { ...query, item };
}

export function usePendingReviewCount() {
  return useQuery({
    queryKey: queryKeys.reviewItems.list({ status: "pending", limit: 1 }),
    queryFn: ({ signal }) =>
      unwrap(
        api.GET("/api/review-items", {
          params: { query: { status: "pending", limit: 1 } },
          signal,
        }),
      ),
    select: (page) => page.total,
    refetchInterval: 30_000,
  });
}

type Decision = { id: string; notes?: string };

export function useApproveReviewItem() {
  return useDecideReviewItem("approved");
}

export function useRejectReviewItem() {
  return useDecideReviewItem("rejected");
}

function useDecideReviewItem(status: "approved" | "rejected") {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, notes }: Decision) => {
      const init = { params: { path: { item_id: id } }, body: notes ? { notes } : null };
      return unwrap(
        status === "approved"
          ? api.POST("/api/review-items/{item_id}/approve", init)
          : api.POST("/api/review-items/{item_id}/reject", init),
      );
    },
    onMutate: async ({ id, notes }) => {
      await queryClient.cancelQueries({ queryKey: queryKeys.reviewItems.all });
      const previous = queryClient.getQueriesData<Page<ReviewItem>>({
        queryKey: queryKeys.reviewItems.all,
      });
      for (const [key, page] of previous) {
        if (page) {
          queryClient.setQueryData(key, applyDecision(page, key, id, status, notes ?? null));
        }
      }
      return { previous };
    },
    onError: (error, _decision, context) => {
      for (const [key, page] of context?.previous ?? []) {
        queryClient.setQueryData(key, page);
      }
      toast.error(`Could not ${status === "approved" ? "approve" : "reject"} item`, {
        description: error.message,
      });
    },
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
        // Deciding a review moves the underlying application or draft along too.
        queryClient.invalidateQueries({ queryKey: queryKeys.applications.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.outreachDrafts.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.events.all }),
      ]),
  });
}

function applyDecision(
  page: Page<ReviewItem>,
  key: QueryKey,
  id: string,
  status: ReviewStatus,
  notes: string | null,
): Page<ReviewItem> {
  const filter = (key[2] as ReviewItemsQuery | undefined)?.status;
  if (filter && filter !== status) {
    // Count drops even when the item is on another page of this list (e.g. the limit=1 badge).
    const items = page.items.filter((item) => item.id !== id);
    return { ...page, items, total: Math.max(0, page.total - 1) };
  }
  return {
    ...page,
    items: page.items.map((item) =>
      item.id === id ? { ...item, status, notes, resolved_at: new Date().toISOString() } : item,
    ),
  };
}
