import { act, waitFor } from "@testing-library/react";
import { delay } from "msw";
import { describe, expect, it } from "vitest";

import type { Page, ReviewItem } from "@/lib/api/types";
import { makeReviewItem, page } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderHookWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { queryKeys } from "./keys";
import { useApproveReviewItem, useRejectReviewItem } from "./review-items";

const pendingKey = queryKeys.reviewItems.list({ status: "pending" });
const allKey = queryKeys.reviewItems.list();

function seed() {
  const item = makeReviewItem();
  const other = makeReviewItem();
  return { item, other, pending: page([item, other]), all: page([item, other]) };
}

describe("review item decisions", () => {
  it("drops the item from pending lists before the server answers", async () => {
    const { item, other, pending, all } = seed();
    server.use(
      mockApi.post("/api/review-items/{item_id}/approve", async () => {
        await delay(50);
        return makeReviewItem({ ...item, status: "approved" });
      }),
    );
    const { result, queryClient } = renderHookWithProviders(useApproveReviewItem);
    queryClient.setQueryData(pendingKey, pending);
    queryClient.setQueryData(allKey, all);

    act(() => result.current.mutate({ id: item.id }));

    await waitFor(() => {
      const optimistic = queryClient.getQueryData<Page<ReviewItem>>(pendingKey);
      expect(optimistic?.items).toEqual([other]);
      expect(optimistic?.total).toBe(1);
    });
    expect(queryClient.getQueryData<Page<ReviewItem>>(allKey)?.items[0].status).toBe("approved");
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
  });

  it("restores the cache when the server refuses", async () => {
    const { item, pending } = seed();
    server.use(
      mockApi.post("/api/review-items/{item_id}/reject", () =>
        apiError(409, "already_resolved", "Review item is already resolved"),
      ),
      // Keep the post-error refetch from overwriting what we assert on.
      mockApi.get("/api/review-items", () => pending),
    );
    const { result, queryClient } = renderHookWithProviders(useRejectReviewItem);
    queryClient.setQueryData(pendingKey, pending);

    act(() => result.current.mutate({ id: item.id, notes: "not a fit" }));

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toBe("Review item is already resolved");
    expect(queryClient.getQueryData(pendingKey)).toEqual(pending);
  });
});
