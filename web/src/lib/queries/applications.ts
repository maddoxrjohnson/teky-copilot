import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { ApplicationCreate, ApplicationStatus, QueryOf } from "@/lib/api/types";

import { queryKeys } from "./keys";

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

export function useApplication(id: string, { enabled = true }: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: queryKeys.applications.detail(id),
    enabled,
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
    onSettled: (_data, _error, id) =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.applications.detail(id) }),
        queryClient.invalidateQueries({ queryKey: queryKeys.events.all }),
      ]),
  });
}
