import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { QueryOf } from "@/lib/api/types";

import { queryKeys } from "./keys";

export function useAnalytics(query: QueryOf<"/api/analytics"> = {}) {
  return useQuery({
    queryKey: queryKeys.analytics.range(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/analytics", { params: { query }, signal })),
    placeholderData: (previous) => previous,
  });
}
