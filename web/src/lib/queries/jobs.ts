import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { DescriptionIn, QueryOf } from "@/lib/api/types";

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

/** Alerts carry no description; the user pastes one, and the worker rescores the job with it. */
export function useSetJobDescription(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (body: DescriptionIn) =>
      unwrap(api.PUT("/api/jobs/{job_id}/description", { params: { path: { job_id: id } }, body })),
    onSuccess: (job) => queryClient.setQueryData(queryKeys.jobs.detail(id), job),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.jobs.all }),
  });
}
