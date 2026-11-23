import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { RatingIn } from "@/lib/api/types";

import { queryKeys } from "./keys";

/** The next job to rate, leaving out the ones skipped this visit. */
export function useNextToRate(skip: string[]) {
  return useQuery({
    queryKey: queryKeys.ratings.next(skip),
    queryFn: ({ signal }) =>
      unwrap(api.GET("/api/ratings/next", { params: { query: { skip } }, signal })),
    placeholderData: (previous) => previous,
  });
}

export function useRateJob() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ jobId, ...body }: RatingIn & { jobId: string }) =>
      unwrap(api.PUT("/api/jobs/{job_id}/rating", { params: { path: { job_id: jobId } }, body })),
    onError: (error) => toast.error("Couldn’t save that rating", { description: error.message }),
    // Returned so the save counts as pending until the next job has loaded.
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.ratings.all }),
  });
}
