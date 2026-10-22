import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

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

/** Look for every waiting job on its company's ATS again, in an ingest run queued now. */
export function useRecheckJobs() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/jobs/recheck")),
    onSuccess: ({ jobs, companies }) => {
      if (jobs === 0) toast.info("No job is waiting for a description");
      else
        toast.success(`Re-checking ${jobs} ${jobs === 1 ? "job" : "jobs"}`, {
          description: `Looking for them on ${companies} ${companies === 1 ? "company’s" : "companies’"} own hiring sites. Matches get their description and a fresh score in a few minutes.`,
        });
    },
    onError: (error) => toast.error("Couldn’t start the re-check", { description: error.message }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.jobs.all }),
  });
}

/** Score every open job not applied to again, after a change to the profile or preferences. */
export function useRescoreJobs() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () => unwrap(api.POST("/api/jobs/rescore")),
    onSuccess: ({ jobs }) => {
      if (jobs === 0) toast.info("No open job to rescore");
      else
        toast.success(`Rescoring ${jobs} ${jobs === 1 ? "job" : "jobs"}`, {
          description: "New scores show up over the next few minutes.",
        });
    },
    onError: (error) => toast.error("Couldn’t start the rescore", { description: error.message }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.jobs.all }),
  });
}
