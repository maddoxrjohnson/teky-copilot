import { queryOptions, useMutation, useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { RoleAnswer, RoleBulletsOut, RoleQuestionsOut } from "@/lib/api/types";

import { queryKeys } from "./keys";

export const masterResumeQuery = queryOptions({
  queryKey: queryKeys.resume.master,
  queryFn: ({ signal }) => unwrap(api.GET("/api/resume/master", { signal })),
});

export function useMasterResume() {
  return useQuery(masterResumeQuery);
}

/** The last resume upload and how reading it went; "none" until one is uploaded. */
export function useResumeImport() {
  return useQuery({
    queryKey: queryKeys.resume.upload,
    queryFn: ({ signal }) => unwrap(api.GET("/api/resume/import", { signal })),
  });
}

export function useResumeVersion(id: string | null) {
  return useQuery({
    queryKey: queryKeys.resume.version(id ?? ""),
    queryFn: ({ signal }) =>
      unwrap(
        api.GET("/api/resume-versions/{version_id}", {
          params: { path: { version_id: id ?? "" } },
          signal,
        }),
      ),
    enabled: id !== null,
  });
}

type RoleAnswers = { roleId: string; answers: RoleAnswer[] };

/** The next questions about a job, following up on the answers so far; [] when there's nothing left. */
// onSuccess is passed to the hook, not to mutate(), so it still runs after the page is left.
export function useRoleQuestions({
  onSuccess,
}: { onSuccess?: (data: RoleQuestionsOut, variables: RoleAnswers) => void } = {}) {
  return useMutation({
    onSuccess,
    mutationFn: ({ roleId, answers }: RoleAnswers) =>
      unwrap(
        api.POST("/api/resume/master/roles/{role_id}/questions", {
          params: { path: { role_id: roleId } },
          body: { answers },
        }),
      ),
  });
}

/** Draft bullets for a job from the answers alone; nothing is saved until the person adds them. */
export function useRoleBullets({
  onSuccess,
}: { onSuccess?: (data: RoleBulletsOut, variables: RoleAnswers) => void } = {}) {
  return useMutation({
    onSuccess,
    mutationFn: ({ roleId, answers }: RoleAnswers) =>
      unwrap(
        api.POST("/api/resume/master/roles/{role_id}/bullets", {
          params: { path: { role_id: roleId } },
          body: { answers },
        }),
      ),
  });
}
