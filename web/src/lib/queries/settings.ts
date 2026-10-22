import { useMutation, useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";

import { queryKeys } from "./keys";

export function usePreferences() {
  return useQuery({
    queryKey: queryKeys.preferences,
    queryFn: ({ signal }) => unwrap(api.GET("/api/preferences", { signal })),
  });
}

export function useAppSettings() {
  return useQuery({
    queryKey: queryKeys.settings,
    queryFn: ({ signal }) => unwrap(api.GET("/api/settings", { signal })),
  });
}

export function useAtsAccounts() {
  return useQuery({
    queryKey: queryKeys.atsAccounts,
    queryFn: ({ signal }) => unwrap(api.GET("/api/settings/ats-accounts", { signal })),
  });
}

/** Never cached: the password is fetched each time it's shown and kept only in the card. */
export function useRevealPassword() {
  return useMutation({
    mutationFn: (id: string) =>
      unwrap(
        api.POST("/api/settings/ats-accounts/{account_id}/password", {
          params: { path: { account_id: id } },
          // The API takes dashboard writes only as JSON, so a cross-site form can't fake one.
          headers: { "Content-Type": "application/json" },
        }),
      ),
  });
}
