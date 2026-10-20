import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { QueryOf } from "@/lib/api/types";

import { queryKeys } from "./keys";

export function useJobs(query: QueryOf<"/api/jobs"> = {}) {
  return useQuery({
    queryKey: queryKeys.jobs.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/jobs", { params: { query }, signal })),
    placeholderData: (previous) => previous,
  });
}

export function useJob(id: string) {
  return useQuery({
    queryKey: queryKeys.jobs.detail(id),
    queryFn: ({ signal }) =>
      unwrap(api.GET("/api/jobs/{job_id}", { params: { path: { job_id: id } }, signal })),
  });
}
