import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { API_URL, api, unwrap } from "@/lib/api/client";

import { queryKeys } from "./keys";

/** LinkedIn's limit for a connection note on a paid account; free accounts get 200. */
export const NOTE_LIMIT = 300;

export function useCopilotPairings() {
  return useQuery({
    queryKey: queryKeys.copilot.pairings,
    queryFn: ({ signal }) => unwrap(api.GET("/api/copilot/pairings", { signal })),
  });
}

export function useCreatePairing() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (label: string | null) =>
      unwrap(api.POST("/api/copilot/pairings", { body: { label } })),
    onError: (error) => toast.error("Could not pair", { description: error.message }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.copilot.pairings }),
  });
}

export function useRevokePairing() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async (id: string) => {
      const { error, response } = await api.DELETE("/api/copilot/pairings/{pairing_id}", {
        params: { path: { pairing_id: id } },
      });
      if (error !== undefined || !response.ok) await unwrap({ error, response });
    },
    onSuccess: () => toast.success("Pairing revoked"),
    onError: (error) => toast.error("Could not revoke", { description: error.message }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.copilot.pairings }),
  });
}

export function useCopilotWaiting() {
  return useQuery({
    queryKey: queryKeys.copilot.waiting,
    queryFn: ({ signal }) => unwrap(api.GET("/api/copilot/waiting", { signal })),
  });
}

export function useMarkSubmitted() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      unwrap(
        api.POST("/api/copilot/waiting/{application_id}/submitted", {
          params: { path: { application_id: id } },
          // The API takes dashboard writes only as JSON, so a cross-site form can't fake one.
          headers: { "Content-Type": "application/json" },
        }),
      ),
    onSuccess: () => toast.success("Marked as submitted"),
    onError: (error) => toast.error("Could not mark it submitted", { description: error.message }),
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.copilot.waiting }),
        queryClient.invalidateQueries({ queryKey: queryKeys.applications.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.events.all }),
      ]),
  });
}

/** The queue's links are relative to the API. */
export function apiHref(path: string) {
  return `${API_URL}${path}`;
}
