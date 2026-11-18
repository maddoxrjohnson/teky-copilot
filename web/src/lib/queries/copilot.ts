import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";

import { invalidateApplication } from "./applications";
import { queryKeys } from "./keys";

/** LinkedIn's limit for a connection note on a paid account; free accounts get 200. */
export const NOTE_LIMIT = 300;

export function useCopilotPairings() {
  return useQuery({
    queryKey: queryKeys.copilot.pairings,
    queryFn: ({ signal }) => unwrap(api.GET("/api/copilot/pairings", { signal })),
  });
}

export function useCopilotExtension() {
  return useQuery({
    queryKey: queryKeys.copilot.extension,
    queryFn: ({ signal }) => unwrap(api.GET("/api/copilot/extension", { signal })),
  });
}

/** Whether dotted version `latest` is newer than `installed`, comparing each part as a number. */
export function isNewerVersion(latest: string, installed: string): boolean {
  const a = latest.split(".").map(Number);
  const b = installed.split(".").map(Number);
  for (let i = 0; i < Math.max(a.length, b.length); i++) {
    const diff = (a[i] ?? 0) - (b[i] ?? 0);
    if (diff !== 0) return diff > 0;
  }
  return false;
}

export function useCreatePairing() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (label: string | null) =>
      unwrap(api.POST("/api/copilot/pairings", { body: { label } })),
    onError: (error) => toast.error("Could not pair", { description: error.message }),
    onSettled: () => {
      // The setup wizard shows whether a browser is paired.
      void queryClient.invalidateQueries({ queryKey: queryKeys.onboarding });
      return queryClient.invalidateQueries({ queryKey: queryKeys.copilot.pairings });
    },
  });
}

export function useRevokePairing() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (id: string) =>
      unwrap(
        api.DELETE("/api/copilot/pairings/{pairing_id}", { params: { path: { pairing_id: id } } }),
      ),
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
    onSettled: (_data, _error, id) =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.copilot.waiting }),
        invalidateApplication(queryClient, id),
      ]),
  });
}
