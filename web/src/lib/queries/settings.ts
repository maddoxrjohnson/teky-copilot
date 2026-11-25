import { queryOptions, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { Preferences, SchoolNames } from "@/lib/api/types";

import { queryKeys } from "./keys";

export const preferencesQuery = queryOptions({
  queryKey: queryKeys.preferences,
  queryFn: ({ signal }) => unwrap(api.GET("/api/preferences", { signal })),
});

export function usePreferences() {
  return useQuery(preferencesQuery);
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

/** Lets Teky sign in again on a site where its password reset didn't help. */
export function useMarkAccountFixed() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) =>
      unwrap(
        api.POST("/api/settings/ats-accounts/{account_id}/fixed", {
          params: { path: { account_id: id } },
          headers: { "Content-Type": "application/json" },
        }),
      ),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.atsAccounts }),
  });
}

export function useSavePreferences() {
  const queryClient = useQueryClient();

  // The form shows the error inline, so no error toast here.
  return useMutation({
    mutationFn: (body: Preferences) => unwrap(api.PUT("/api/preferences", { body })),
    onSuccess: (saved) => {
      queryClient.setQueryData(queryKeys.preferences, saved);
      toast.success("Preferences saved");
    },
    // The settings page derives its caps, time zone and alert-email flag from the preferences.
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.settings }),
  });
}

export function useSchoolNames() {
  return useQuery({
    queryKey: queryKeys.schoolNames,
    queryFn: ({ signal }) => unwrap(api.GET("/api/profile/school-names", { signal })),
  });
}

/** The card shows the error inline, so no error toast here. */
export function useSaveSchoolNames() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: SchoolNames) => unwrap(api.PUT("/api/profile/school-names", { body })),
    // The profile key is a prefix of the school names', so this refreshes both.
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.profile }),
  });
}
