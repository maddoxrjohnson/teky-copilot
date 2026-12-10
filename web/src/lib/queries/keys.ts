import type { QueryOf } from "@/lib/api/types";

/**
 * Every query key starts with its domain so `invalidateQueries({ queryKey: queryKeys.x.all })`
 * hits all lists and details of that domain at once.
 */
export const queryKeys = {
  health: ["health"] as const,
  reviewItems: {
    all: ["review-items"] as const,
    list: (query: QueryOf<"/api/review-items"> = {}) => ["review-items", "list", query] as const,
  },
  applications: {
    all: ["applications"] as const,
    lists: ["applications", "list"] as const,
    list: (query: QueryOf<"/api/applications"> = {}) => ["applications", "list", query] as const,
    detail: (id: string) => ["applications", "detail", id] as const,
    prepared: (id: string) => ["applications", "prepared", id] as const,
  },
  // Kept in the browser only: what this page queued for the worker and is waiting on.
  queuedWork: (applicationId: string) => ["queued-work", applicationId] as const,
  jobs: {
    all: ["jobs"] as const,
    list: (query: QueryOf<"/api/jobs"> = {}) => ["jobs", "list", query] as const,
    detail: (id: string) => ["jobs", "detail", id] as const,
  },
  ratings: {
    all: ["ratings"] as const,
    next: (skip: string[]) => ["ratings", "next", skip] as const,
  },
  outreachDrafts: {
    all: ["outreach-drafts"] as const,
    list: (query: QueryOf<"/api/outreach-drafts"> = {}) =>
      ["outreach-drafts", "list", query] as const,
    detail: (id: string) => ["outreach-drafts", "detail", id] as const,
    thread: (id: string) => ["outreach-drafts", "thread", id] as const,
  },
  contacts: {
    all: ["contacts"] as const,
    list: (companyId: string, applicationId?: string) =>
      ["contacts", "list", companyId, applicationId ?? null] as const,
  },
  events: {
    all: ["events"] as const,
    list: (query: QueryOf<"/api/events"> = {}) => ["events", "list", query] as const,
  },
  companies: {
    all: ["companies"] as const,
    list: (query: QueryOf<"/api/companies"> = {}) => ["companies", "list", query] as const,
  },
  resume: {
    all: ["resume"] as const,
    master: ["resume", "master"] as const,
    upload: ["resume", "upload"] as const,
    version: (id: string) => ["resume", "versions", id] as const,
  },
  copilot: {
    all: ["copilot"] as const,
    pairings: ["copilot", "pairings"] as const,
    extension: ["copilot", "extension"] as const,
    waiting: ["copilot", "waiting"] as const,
  },
  analytics: {
    all: ["analytics"] as const,
    range: (query: QueryOf<"/api/analytics"> = {}) => ["analytics", query] as const,
  },
  preferences: ["preferences"] as const,
  profile: ["profile"] as const,
  schoolNames: ["profile", "school-names"] as const,
  answers: ["answers"] as const,
  openQuestions: ["questions", "open"] as const,
  onboarding: ["onboarding"] as const,
  settings: ["settings"] as const,
  atsAccounts: ["ats-accounts"] as const,
  watchlist: ["watchlist"] as const,
};
