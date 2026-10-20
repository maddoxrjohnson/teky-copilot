import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { QueryOf } from "@/lib/api/types";

import { queryKeys } from "./keys";
import { plural } from "@/lib/format";

export function useOutreachDrafts(query: QueryOf<"/api/outreach-drafts"> = {}) {
  return useQuery({
    queryKey: queryKeys.outreachDrafts.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/outreach-drafts", { params: { query }, signal })),
    placeholderData: (previous) => previous,
  });
}

export function useOutreachDraft(id: string | null) {
  return useQuery({
    enabled: id !== null,
    queryKey: queryKeys.outreachDrafts.detail(id ?? ""),
    queryFn: ({ signal }) =>
      unwrap(
        api.GET("/api/outreach-drafts/{draft_id}", {
          params: { path: { draft_id: id ?? "" } },
          signal,
        }),
      ),
  });
}

export function useOutreachThread(id: string, enabled = true) {
  return useQuery({
    enabled,
    queryKey: queryKeys.outreachDrafts.thread(id),
    queryFn: ({ signal }) =>
      unwrap(
        api.GET("/api/outreach-drafts/{draft_id}/thread", {
          params: { path: { draft_id: id } },
          signal,
        }),
      ),
  });
}

export function useEditOutreachDraft(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (body: { subject?: string | null; body?: string }) =>
      unwrap(
        api.PATCH("/api/outreach-drafts/{draft_id}", {
          params: { path: { draft_id: id } },
          body,
        }),
      ),
    onSuccess: (draft) => {
      queryClient.setQueryData(queryKeys.outreachDrafts.detail(id), draft);
      toast.success("Draft saved", {
        description: draft.violations.length
          ? `The check found ${plural(draft.violations.length, "thing")} to fix.`
          : "It passed the check.",
      });
    },
    onError: (error) => toast.error("Could not save the draft", { description: error.message }),
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.outreachDrafts.all }),
        // The review item's reason follows the check.
        queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
      ]),
  });
}
