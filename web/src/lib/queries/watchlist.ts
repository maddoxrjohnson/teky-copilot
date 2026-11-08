import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";

import { queryKeys } from "./keys";

export function useWatchlist() {
  return useQuery({
    queryKey: queryKeys.watchlist,
    queryFn: ({ signal }) =>
      unwrap(api.GET("/api/watchlist", { params: { query: { limit: 200 } }, signal })),
  });
}

export function useAddWatched() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (body: { name: string } | { careers_url: string }) =>
      unwrap(api.POST("/api/watchlist", { body })),
    onError: (error) => toast.error("Couldn’t add the company", { description: error.message }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.watchlist }),
  });
}

export function useSetWatched() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, watched }: { id: string; watched: boolean }) =>
      unwrap(
        api.PATCH("/api/watchlist/{company_id}", {
          params: { path: { company_id: id } },
          body: { watched },
        }),
      ),
    onError: (error) => toast.error("Couldn’t update the company", { description: error.message }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.watchlist }),
  });
}
