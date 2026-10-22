import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { ApiError, api, apiUrl, unwrap } from "@/lib/api/client";
import type {
  AnswerEdit,
  ApplicationCreate,
  ApplicationOutcome,
  ApplicationExists,
  ApplicationStatus,
  PreparedForm,
  QueryOf,
} from "@/lib/api/types";

import { queryKeys } from "./keys";

/**
 * Refresh everything a change to one application shows up in: its page, its form, the lists,
 * the review queue (and the sidebar count), the timeline and the stats.
 */
export function invalidateApplication(queryClient: QueryClient, id: string) {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: queryKeys.applications.detail(id) }),
    queryClient.invalidateQueries({ queryKey: queryKeys.applications.prepared(id) }),
    queryClient.invalidateQueries({ queryKey: queryKeys.applications.lists }),
    queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
    queryClient.invalidateQueries({ queryKey: queryKeys.events.all }),
    queryClient.invalidateQueries({ queryKey: queryKeys.analytics.all }),
  ]);
}

/** Statuses the backend accepts POST /tailor from. */
export const TAILORABLE: readonly ApplicationStatus[] = [
  "matched",
  "pending_review",
  "needs_human",
];

export function useApplications(query: QueryOf<"/api/applications"> = {}) {
  return useQuery({
    queryKey: queryKeys.applications.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/applications", { params: { query }, signal })),
    placeholderData: (previous) => previous,
  });
}

export function useApplication(id: string) {
  return useQuery({
    queryKey: queryKeys.applications.detail(id),
    queryFn: ({ signal }) =>
      unwrap(
        api.GET("/api/applications/{application_id}", {
          params: { path: { application_id: id } },
          signal,
        }),
      ),
  });
}

export function useCreateApplication() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (body: ApplicationCreate) => unwrap(api.POST("/api/applications", { body })),
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.applications.all }),
        // A new application can land straight in the review queue.
        queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
      ]),
  });
}

/**
 * Whether a create failed because the job already has an application, and which one. The id is
 * missing only when two creates raced.
 */
export function applicationConflict(error: unknown): { existingId: string | null } | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const body = error.body as Partial<ApplicationExists> | null;
  return { existingId: body?.application_id ?? null };
}

export function useTailorApplication() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      unwrap(
        api.POST("/api/applications/{application_id}/tailor", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: ({ queued }) => {
      if (queued)
        toast.success("Re-tailoring queued", { description: "This takes a few minutes." });
      else toast.info("Already queued", { description: "A tailoring run is waiting to start." });
    },
    onError: (error) => toast.error("Could not re-tailor", { description: error.message }),
    onSettled: (_data, _error, id) => invalidateApplication(queryClient, id),
  });
}

/** Statuses the backend fills the form in from (POST /prepare). */
export const PREPARABLE: readonly ApplicationStatus[] = [
  "tailored",
  "pending_review",
  "needs_human",
];

/** Statuses whose prepared answers can still be edited (PATCH /answers). */
export const ANSWERS_EDITABLE: readonly ApplicationStatus[] = ["pending_review", "needs_human"];

/** The filled-in form, or null when it hasn't been prepared yet. */
export function usePreparedForm(id: string) {
  return useQuery({
    queryKey: queryKeys.applications.prepared(id),
    queryFn: async ({ signal }): Promise<PreparedForm | null> => {
      try {
        return await unwrap(
          api.GET("/api/applications/{application_id}/prepared", {
            params: { path: { application_id: id } },
            signal,
          }),
        );
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
      }
    },
  });
}

export function screenshotUrl(id: string, which: "prepared" | "final", version: string) {
  // The version busts the browser cache when the form is prepared again.
  return apiUrl(`/api/applications/${id}/screenshots/${which}?v=${encodeURIComponent(version)}`);
}

export function useEditAnswers(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (answers: AnswerEdit[]) =>
      unwrap(
        api.PATCH("/api/applications/{application_id}/answers", {
          params: { path: { application_id: id } },
          body: { answers },
        }),
      ),
    onSuccess: (form) => {
      queryClient.setQueryData(queryKeys.applications.prepared(id), form);
      toast.success("Answer saved");
    },
    // The queue shows how many questions are still open, and the timeline records the edit.
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

export function usePrepareApplication() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      unwrap(
        api.POST("/api/applications/{application_id}/prepare", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: ({ queued }) => {
      if (queued)
        toast.success("Filling in the form", { description: "This takes a minute or two." });
      else toast.info("Already queued", { description: "The form is waiting to be filled in." });
    },
    onError: (error) => toast.error("Could not prepare the form", { description: error.message }),
    onSettled: (_data, _error, id) => invalidateApplication(queryClient, id),
  });
}

export function useRecordOutcome(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (outcome: ApplicationOutcome) =>
      unwrap(
        api.PATCH("/api/applications/{application_id}/outcome", {
          params: { path: { application_id: id } },
          body: { outcome },
        }),
      ),
    onSuccess: (application) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      toast.success("Outcome saved");
    },
    onError: (error) => toast.error("Could not save the outcome", { description: error.message }),
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

/** Open the reviewed form, filled in, in a window on the user's screen for them to finish. */
export function useHandoffApplication() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      unwrap(
        api.POST("/api/applications/{application_id}/handoff", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: ({ queued }) => {
      if (queued)
        toast.success("Opening a window on your screen", {
          description: "Solve the CAPTCHA and click submit there. Teky never submits it for you.",
        });
      else toast.info("A window is already open", { description: "Look for it on your taskbar." });
    },
    onError: (error) => toast.error("Could not open a window", { description: error.message }),
    onSettled: (_data, _error, id) => invalidateApplication(queryClient, id),
  });
}

/** Take an application back; Teky never counts a withdrawn one against applying again. */
export function useWithdrawApplication(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/applications/{application_id}/withdraw", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: (application) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      toast.success("Application withdrawn");
    },
    onError: (error) => toast.error("Could not withdraw it", { description: error.message }),
    // A withdrawn application's open review closes with it.
    onSettled: () => invalidateApplication(queryClient, id),
  });
}
