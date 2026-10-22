import { act, waitFor } from "@testing-library/react";
import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import { makeApplication, makePreparedForm, page } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderHookWithProviders } from "@/test/render";
import { server } from "@/test/server";

import {
  useEditAnswers,
  useHandoffApplication,
  usePrepareApplication,
  useRecordOutcome,
  useTailorApplication,
  useWithdrawApplication,
} from "./applications";
import { useMarkSubmitted } from "./copilot";
import { queryKeys } from "./keys";

const application = makeApplication({ status: "needs_human" });
const other = makeApplication();

// Everything one application shows up in, and one thing it doesn't.
const touched: QueryKey[] = [
  queryKeys.applications.detail(application.id),
  queryKeys.applications.prepared(application.id),
  queryKeys.applications.list({ status: "needs_human" }),
  queryKeys.reviewItems.list({ status: "pending", limit: 1 }),
  queryKeys.events.list({ entity_id: application.id }),
  queryKeys.analytics.range(),
];
const untouched = queryKeys.applications.detail(other.id);

function seedCache(queryClient: QueryClient) {
  for (const key of [...touched, untouched]) queryClient.setQueryData(key, {});
}

function invalidated(queryClient: QueryClient, key: QueryKey) {
  return queryClient.getQueryState(key)?.isInvalidated ?? false;
}

async function expectRefreshed(queryClient: QueryClient) {
  await waitFor(() => {
    for (const key of touched) expect(invalidated(queryClient, key), String(key)).toBe(true);
  });
  expect(invalidated(queryClient, untouched)).toBe(false);
}

describe("application mutations", () => {
  it("withdrawing refreshes the review queue, so a closed review can't be approved", async () => {
    server.use(
      mockApi.post("/api/applications/{application_id}/withdraw", () => ({
        ...application,
        status: "withdrawn" as const,
      })),
    );
    const { result, queryClient } = renderHookWithProviders(() =>
      useWithdrawApplication(application.id),
    );
    seedCache(queryClient);

    act(() => result.current.mutate());

    await expectRefreshed(queryClient);
  });

  it("saving an answer refreshes the timeline too", async () => {
    const form = makePreparedForm({ application_id: application.id });
    server.use(mockApi.patch("/api/applications/{application_id}/answers", () => form));
    const { result, queryClient } = renderHookWithProviders(() => useEditAnswers(application.id));
    seedCache(queryClient);

    act(() => result.current.mutate([{ field_key: "name", value: "Sam" }]));

    await expectRefreshed(queryClient);
  });

  it.each([
    ["tailoring", useTailorApplication, "/api/applications/{application_id}/tailor"],
    ["preparing", usePrepareApplication, "/api/applications/{application_id}/prepare"],
    ["handing off", useHandoffApplication, "/api/applications/{application_id}/handoff"],
  ] as const)("%s refreshes the application everywhere", async (_name, hook, path) => {
    server.use(mockApi.post(path, () => ({ application_id: application.id, queued: true }), 202));
    const { result, queryClient } = renderHookWithProviders(hook);
    seedCache(queryClient);

    act(() => result.current.mutate(application.id));

    await expectRefreshed(queryClient);
  });

  it("recording an outcome refreshes the application everywhere", async () => {
    server.use(
      mockApi.patch("/api/applications/{application_id}/outcome", () => ({
        ...application,
        outcome: "interview" as const,
      })),
    );
    const { result, queryClient } = renderHookWithProviders(() => useRecordOutcome(application.id));
    seedCache(queryClient);

    act(() => result.current.mutate("interview"));

    await expectRefreshed(queryClient);
  });

  it("marking a copilot application submitted refreshes it and the queue", async () => {
    server.use(
      mockApi.post("/api/copilot/waiting/{application_id}/submitted", () => ({
        application_id: application.id,
        status: "submitted" as const,
        submitted_at: "2026-10-20T12:00:00Z",
        applied_at: "2026-10-20T12:00:00Z",
      })),
      mockApi.get("/api/copilot/waiting", () => []),
      mockApi.get("/api/applications", () => page([])),
    );
    const { result, queryClient } = renderHookWithProviders(useMarkSubmitted);
    seedCache(queryClient);
    queryClient.setQueryData(queryKeys.copilot.waiting, []);

    act(() => result.current.mutate(application.id));

    await expectRefreshed(queryClient);
    expect(invalidated(queryClient, queryKeys.copilot.waiting)).toBe(true);
  });
});
