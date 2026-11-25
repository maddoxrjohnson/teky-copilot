import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { MasterResume, Preferences, ProfileInput } from "@/lib/api/types";

import { queryKeys } from "./keys";

export function useOnboarding() {
  return useQuery({
    queryKey: queryKeys.onboarding,
    queryFn: ({ signal }) => unwrap(api.GET("/api/onboarding", { signal })),
  });
}

/** Fails with code "profile_missing" until a profile is saved. */
export function useProfile() {
  return useQuery({
    queryKey: queryKeys.profile,
    queryFn: ({ signal }) => unwrap(api.GET("/api/profile", { signal })),
  });
}

/** The resume import, checked every 2 s while the worker is still reading the PDF. */
export function useResumeImportWhileReading() {
  return useQuery({
    queryKey: queryKeys.resume.upload,
    queryFn: ({ signal }) => unwrap(api.GET("/api/resume/import", { signal })),
    refetchInterval: (query) => (query.state.data?.status === "reading" ? 2000 : false),
  });
}

export function useUploadResume() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (file: File) =>
      unwrap(
        api.POST("/api/resume/upload", {
          // The generated type says string; the serializer below sends the File itself.
          body: { file: "" },
          // With FormData the browser sets the multipart Content-Type and its boundary.
          bodySerializer: () => {
            const form = new FormData();
            form.append("file", file);
            return form;
          },
        }),
      ),
    onSuccess: (state) => {
      queryClient.setQueryData(queryKeys.resume.upload, state);
      void queryClient.invalidateQueries({ queryKey: queryKeys.onboarding });
    },
  });
}

export const saveMasterKey = ["resume", "master", "save"] as const;

export function useSaveMasterResume({ onSaved }: { onSaved?: (saved: MasterResume) => void } = {}) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: saveMasterKey,
    // reviewedUpload: the uploaded_at of the draft this was saved from, which marks it checked.
    mutationFn: ({ body, reviewedUpload }: { body: MasterResume; reviewedUpload: string | null }) =>
      unwrap(
        api.PUT("/api/resume/master", {
          body,
          params: { query: reviewedUpload ? { reviewed_upload: reviewedUpload } : {} },
        }),
      ),
    onSuccess: (saved) => {
      queryClient.setQueryData(queryKeys.resume.master, saved);
      void queryClient.invalidateQueries({ queryKey: queryKeys.onboarding });
      // Saving marks the read upload as checked.
      void queryClient.invalidateQueries({ queryKey: queryKeys.resume.upload });
      // Other names are kept for the resume's first school.
      void queryClient.invalidateQueries({ queryKey: queryKeys.schoolNames });
      onSaved?.(saved);
    },
  });
}

export function useSaveProfile() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: ProfileInput) => unwrap(api.PUT("/api/profile", { body })),
    onSuccess: (saved) => {
      queryClient.setQueryData(queryKeys.profile, saved);
      void queryClient.invalidateQueries({ queryKey: queryKeys.onboarding });
      // Salary, start date, relocation and how-you-heard are answers-page questions too.
      void queryClient.invalidateQueries({ queryKey: queryKeys.answers });
    },
  });
}

export function useSaveOnboardingPreferences() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: Preferences) => unwrap(api.PUT("/api/preferences", { body })),
    onSuccess: (saved) => {
      queryClient.setQueryData(queryKeys.preferences, saved);
      void queryClient.invalidateQueries({ queryKey: queryKeys.onboarding });
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.settings }),
  });
}
