import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { Propagated } from "@/lib/api/types";

import { invalidateCopiedTo } from "./applications";
import { queryKeys } from "./keys";

export function useOpenQuestions() {
  return useQuery({
    queryKey: queryKeys.openQuestions,
    queryFn: ({ signal }) => unwrap(api.GET("/api/questions/open", { signal })),
  });
}

type GroupAnswer = { group: string; value: string | string[] };

/** onAnswered is set on the hook, not on mutate(), so it still runs if the card unmounts. */
export function useAnswerGroup(onAnswered?: (propagated: Propagated, answer: GroupAnswer) => void) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ group, value }: GroupAnswer) =>
      unwrap(
        api.POST("/api/questions/{group}/answer", {
          params: { path: { group } },
          body: { value },
        }),
      ),
    onSuccess: (propagated, answer) => {
      invalidateCopiedTo(queryClient, propagated);
      onAnswered?.(propagated, answer);
    },
  });
}

export function useSplitQuestion() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      group,
      applicationId,
      fieldKey,
    }: {
      group: string;
      applicationId: string;
      fieldKey: string;
    }) =>
      unwrap(
        api.POST("/api/questions/{group}/split", {
          params: { path: { group } },
          body: { application_id: applicationId, field_key: fieldKey },
        }),
      ),
    onError: (error) => toast.error("Could not split the question", { description: error.message }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.openQuestions }),
  });
}
