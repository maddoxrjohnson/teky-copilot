import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { QueryOf } from "@/lib/api/types";

import { queryKeys } from "./keys";

export function useEvents(query: QueryOf<"/api/events"> = {}) {
  return useQuery({
    queryKey: queryKeys.events.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/events", { params: { query }, signal })),
  });
}
