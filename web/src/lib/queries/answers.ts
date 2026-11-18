import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { SavedAnswerIn, SavedQuestions } from "@/lib/api/types";

import { queryKeys } from "./keys";

export function useAnswerQuestions({ enabled = true }: { enabled?: boolean } = {}) {
  return useQuery({
    queryKey: queryKeys.answers,
    queryFn: ({ signal }) => unwrap(api.GET("/api/answers/questions", { signal })),
    enabled,
  });
}

export function useSaveAnswer() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, body }: { id: string; body: SavedAnswerIn }) =>
      unwrap(
        api.PUT("/api/answers/{question_id}", { params: { path: { question_id: id } }, body }),
      ),
    onSuccess: (saved) => {
      queryClient.setQueryData<SavedQuestions>(queryKeys.answers, (current) => {
        if (!current) return current;
        const questions = current.questions.map((q) => (q.id === saved.id ? saved : q));
        const unanswered = questions.filter((q) => q.status === "unanswered").length;
        return { ...current, questions, unanswered };
      });
      // Salary, relocation and start date are profile fields the setup form shows too.
      void queryClient.invalidateQueries({ queryKey: queryKeys.profile });
    },
  });
}
