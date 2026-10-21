import { useMutation, useQuery, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { Page, QueryOf, ReviewItem, ReviewKind, ReviewStatus } from "@/lib/api/types";

import { queryKeys } from "./keys";

type ReviewItemsQuery = QueryOf<"/api/review-items">;

/** The queue shows one page of pending items, as many as the endpoint returns at once. */
export const PENDING_REVIEW = { status: "pending", limit: 200 } as const;

export function useReviewItems(query: ReviewItemsQuery = {}) {
  return useQuery({
    queryKey: queryKeys.reviewItems.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/review-items", { params: { query }, signal })),
  });
}

/** The pending review item for an application or outreach draft, if there is one. */
export function usePendingReviewItemFor(subjectId: string, kind?: ReviewKind) {
  const query = useReviewItems({ status: "pending", subject_id: subjectId, ...(kind && { kind }) });
  return { ...query, item: query.data?.items[0] };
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

type Decision = {
  id: string;
  notes?: string;
  /** Approve an email despite the draft check's or the address's warnings. */
  acknowledgeWarnings?: boolean;
  /** Submit this ATS application for real even while dry run is on. */
  submitForReal?: boolean;
};

export function useApproveReviewItem() {
  return useDecideReviewItem("approved");
}

export function useRejectReviewItem() {
  return useDecideReviewItem("rejected");
}

function useDecideReviewItem(status: "approved" | "rejected") {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, notes, acknowledgeWarnings, submitForReal }: Decision) => {
      const body =
        notes || acknowledgeWarnings || submitForReal
          ? {
              notes: notes ?? null,
              acknowledge_warnings: acknowledgeWarnings ?? false,
              submit_for_real: submitForReal ?? false,
            }
          : null;
      const init = { params: { path: { item_id: id } }, body };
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
