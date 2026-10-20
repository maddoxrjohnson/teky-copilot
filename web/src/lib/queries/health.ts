import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { Health } from "@/lib/api/types";

import { queryKeys } from "./keys";

export function useHealth() {
  return useQuery({
    queryKey: queryKeys.health,
    queryFn: async ({ signal }) => {
      const result = await api.GET("/health", { signal });
      // /health answers 503 with the same body when the database is down
      if (result.response.status === 503) return result.error as unknown as Health;
      return unwrap(result);
    },
    refetchInterval: 30_000,
    retry: false,
  });
}
