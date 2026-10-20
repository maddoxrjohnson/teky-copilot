import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { QueryOf } from "@/lib/api/types";

import { queryKeys } from "./keys";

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
