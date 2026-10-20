import { useQuery } from "@tanstack/react-query";

import { api, unwrap } from "@/lib/api/client";
import type { Company } from "@/lib/api/types";

import { queryKeys } from "./keys";

const query = { limit: 200 };

/**
 * Company names keyed by id. Job lists only carry `company_id`, so tables look names up here;
 * this reads the first 200 companies, which is plenty for a personal search.
 */
export function useCompanyNames() {
  return useQuery({
    queryKey: queryKeys.companies.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/companies", { params: { query }, signal })),
    select: (page) => new Map(page.items.map((company: Company) => [company.id, company.name])),
    staleTime: 5 * 60_000,
  });
}
