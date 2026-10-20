import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { QueryOf } from "@/lib/api/types";

import { queryKeys } from "./keys";

export function useOutreachDrafts(
  query: QueryOf<"/api/outreach-drafts"> = {},
  { enabled = true }: { enabled?: boolean } = {},
) {
  return useQuery({
    enabled,
    queryKey: queryKeys.outreachDrafts.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/outreach-drafts", { params: { query }, signal })),
    placeholderData: (previous) => previous,
  });
}
