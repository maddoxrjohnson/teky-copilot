"use client";

import { useSearchParams } from "next/navigation";
import { useCallback } from "react";

import { useSetSearchParams } from "./use-set-search-params";

/** The list offset kept in `?page=` (1-based, omitted on page 1). */
export function usePageParam(pageSize: number) {
  const searchParams = useSearchParams();
  const setParams = useSetSearchParams();
  const page = Number(searchParams.get("page"));
  const offset = Number.isInteger(page) && page > 1 ? (page - 1) * pageSize : 0;

  const setOffset = useCallback(
    (next: number) => {
      const nextPage = Math.floor(next / pageSize) + 1;
      setParams({ page: nextPage > 1 ? String(nextPage) : null });
    },
    [pageSize, setParams],
  );

  return { offset, setOffset };
}
