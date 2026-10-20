import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";

import { queryKeys } from "./keys";

export function useMasterResume() {
  return useQuery({
    queryKey: queryKeys.resume.master,
    queryFn: ({ signal }) => unwrap(api.GET("/api/resume/master", { signal })),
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
