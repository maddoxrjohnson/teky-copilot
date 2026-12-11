import { act, waitFor } from "@testing-library/react";
import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { makeApplication, makePreparedForm, page } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderHookWithProviders } from "@/test/render";
import { server } from "@/test/server";

import {
  isWorking,
  useApplication,
  useEditAnswers,
  useHandoffApplication,
  usePrepareApplication,
  useQueuedWork,
  useRecordOutcome,
  useSetResumeMode,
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

    act(() =>
      result.current.mutate([
        { field_key: "name", value: "Sam", remember: false, save_to_records: false },
      ]),
    );

    await expectRefreshed(queryClient);
  });

  it("an answer saved to his records refreshes the master resume too", async () => {
    const form = makePreparedForm({ application_id: application.id });
    server.use(mockApi.patch("/api/applications/{application_id}/answers", () => form));
    const { result, queryClient } = renderHookWithProviders(() => useEditAnswers(application.id));
    seedCache(queryClient);
    queryClient.setQueryData(queryKeys.resume.master, {});

    act(() =>
      result.current.mutate([
        { field_key: "#start-year--0", value: "2023", remember: false, save_to_records: true },
      ]),
    );

    await expectRefreshed(queryClient);
    expect(invalidated(queryClient, queryKeys.resume.master)).toBe(true);
  });

  it("an answer saved for next time refreshes the saved answers too", async () => {
    const form = makePreparedForm({ application_id: application.id });
    server.use(mockApi.patch("/api/applications/{application_id}/answers", () => form));
    const { result, queryClient } = renderHookWithProviders(() => useEditAnswers(application.id));
    seedCache(queryClient);
    for (const key of [queryKeys.answers, queryKeys.profile]) queryClient.setQueryData(key, {});

    act(() =>
      result.current.mutate([
        { field_key: "name", value: "Sam", remember: true, save_to_records: false },
      ]),
    );

    await expectRefreshed(queryClient);
    expect(invalidated(queryClient, queryKeys.answers)).toBe(true);
    expect(invalidated(queryClient, queryKeys.profile)).toBe(true);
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

describe("isWorking", () => {
  const since = "2026-10-20T12:00:00Z";
  const later = "2026-10-20T12:03:00Z";

  it("keeps checking an approved or submitting ATS application", () => {
    expect(isWorking(makeApplication({ status: "approved" }), null)).toBe(true);
    expect(isWorking(makeApplication({ status: "submitting" }), null)).toBe(true);
    expect(isWorking(makeApplication({ status: "approved", channel: "copilot" }), null)).toBe(
      false,
    );
    expect(isWorking(makeApplication({ status: "needs_human" }), null)).toBe(false);
  });

  it("waits for a queued prepare until the application changes", () => {
    const work = { kind: "prepare", since } as const;
    const stuck = makeApplication({ status: "needs_human", updated_at: since });
    expect(isWorking(stuck, work)).toBe(true);
    // Stuck again on something else still counts as done.
    expect(isWorking({ ...stuck, updated_at: later }, work)).toBe(false);
    expect(isWorking({ ...stuck, status: "pending_review", updated_at: later }, work)).toBe(false);
  });

  it("waits for a queued hand-off of a form a CAPTCHA stopped", () => {
    const work = { kind: "handoff", since } as const;
    expect(isWorking(makeApplication({ status: "captcha" }), work)).toBe(true);
    expect(isWorking(makeApplication({ status: "submitted" }), work)).toBe(false);
  });

  it("waits through tailored, since the form is filled in next", () => {
    const work = { kind: "tailor", since } as const;
    const app = makeApplication({ status: "tailored", updated_at: later });
    expect(isWorking(app, work)).toBe(true);
    expect(isWorking({ ...app, status: "pending_review" }, work)).toBe(false);
    expect(isWorking({ ...app, channel: "copilot", status: "pending_review" }, work)).toBe(false);
  });

  it("waits for a handed-off form to be submitted", () => {
    const work = { kind: "handoff", since } as const;
    const app = makeApplication({ status: "needs_human", handed_off_at: later, updated_at: later });
    expect(isWorking(app, work)).toBe(true);
    expect(isWorking({ ...app, status: "submitted" }, work)).toBe(false);
  });
});

describe("useApplication polling", () => {
  afterEach(() => vi.useRealTimers());

  it("gives up on work the worker never picks up", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const stuck = makeApplication({ status: "needs_human" });
    let polls = 0;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => {
        polls += 1;
        return stuck;
      }),
      mockApi.post(
        "/api/applications/{application_id}/prepare",
        () => ({ application_id: stuck.id, queued: true }),
        202,
      ),
    );
    const { result } = renderHookWithProviders(() => ({
      application: useApplication(stuck.id),
      work: useQueuedWork(stuck.id),
      prepare: usePrepareApplication(),
    }));
    await waitFor(() => expect(result.current.application.isSuccess).toBe(true));

    act(() => result.current.prepare.mutate(stuck.id));
    await waitFor(() => expect(result.current.work?.kind).toBe("prepare"));
    const before = polls;
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(polls).toBeGreaterThan(before + 5);

    await act(() => vi.advanceTimersByTimeAsync(15 * 60_000));
    expect(result.current.work).toBeNull();
    const after = polls;
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(polls).toBe(after);
  }, 20_000);

  it("keeps checking after a resume switch, which itself changes the application", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const before = makeApplication({
      status: "pending_review",
      updated_at: "2026-10-20T12:00:00Z",
    });
    // The switch saves the choice, so the application comes back changed before any new resume.
    const switched = {
      ...before,
      resume_mode: "as_is" as const,
      updated_at: "2026-10-20T12:01:00Z",
    };
    let current = before;
    let polls = 0;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => {
        polls += 1;
        return current;
      }),
      mockApi.put("/api/applications/{application_id}/resume-mode", () => {
        current = switched;
        return {
          application_id: before.id,
          resume_mode: "as_is" as const,
          effective_mode: "as_is" as const,
          queued: true,
          updated_at: switched.updated_at,
        };
      }),
    );
    const { result } = renderHookWithProviders(() => ({
      application: useApplication(before.id),
      work: useQueuedWork(before.id),
      setMode: useSetResumeMode(),
    }));
    await waitFor(() => expect(result.current.application.isSuccess).toBe(true));

    act(() => result.current.setMode.mutate({ id: before.id, mode: "as_is" }));
    await waitFor(() => expect(result.current.work?.since).toBe(switched.updated_at));
    await waitFor(() =>
      expect(result.current.application.data?.updated_at).toBe(switched.updated_at),
    );
    const seen = polls;
    await act(() => vi.advanceTimersByTimeAsync(60_000));
    expect(polls).toBeGreaterThan(seen + 5);
    expect(result.current.work).not.toBeNull();
  }, 20_000);
});
