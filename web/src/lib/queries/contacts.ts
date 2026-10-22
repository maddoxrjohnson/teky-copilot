import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { api, unwrap } from "@/lib/api/client";
import type { OutreachKind } from "@/lib/api/types";

import { queryKeys } from "./keys";

const POLL_MS = 3_000;
// Discovery is rate limited per host and can take a while; past this the button frees up again.
const GIVE_UP_MS = 15 * 60_000;
const RUN_EVENT = "contacts_discovered";

export function useCompanyContacts(companyId: string, applicationId?: string) {
  return useQuery({
    queryKey: queryKeys.contacts.list(companyId, applicationId),
    queryFn: ({ signal }) =>
      unwrap(
        api.GET("/api/companies/{company_id}/contacts", {
          params: {
            path: { company_id: companyId },
            query: applicationId ? { application_id: applicationId } : {},
          },
          signal,
        }),
      ),
  });
}

/**
 * Queue a discovery run and poll until the worker records it finished on the company. Runs are
 * counted rather than timed, so a browser clock that disagrees with the server's can't confuse it.
 */
export function useDiscoverContacts(companyId: string, applicationId?: string) {
  const queryClient = useQueryClient();
  // How many runs had finished when this one was queued.
  const [waiting, setWaiting] = useState<{ runs: number } | null>(null);
  const query = { entity_id: companyId, kind: RUN_EVENT, newest_first: true, limit: 1 };
  const runs = useQuery({
    queryKey: queryKeys.events.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/events", { params: { query }, signal })),
    refetchInterval: (latest) =>
      waiting && (latest.state.data?.total ?? 0) <= waiting.runs ? POLL_MS : false,
  });
  const finished = runs.data?.total ?? 0;
  const done = waiting !== null && finished > waiting.runs;
  const created = (runs.data?.items[0]?.payload as { created?: number } | undefined)?.created ?? 0;

  useEffect(() => {
    if (!done) return;
    toast.success(
      created ? `Found ${created} new ${created === 1 ? "person" : "people"}` : "No one new",
    );
    void queryClient.invalidateQueries({ queryKey: queryKeys.contacts.all });
  }, [done, created, queryClient]);

  // A worker that never picks the job up shouldn't leave the button stuck. Cleared on unmount
  // or when the run finishes, so it never fires into a page that has moved on.
  useEffect(() => {
    if (!waiting || done) return;
    const timer = setTimeout(
      () => setWaiting((current) => (current === waiting ? null : current)),
      GIVE_UP_MS,
    );
    return () => clearTimeout(timer);
  }, [waiting, done]);

  const start = useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/companies/{company_id}/contacts/discover", {
          params: { path: { company_id: companyId } },
          body: applicationId ? { application_id: applicationId } : null,
        }),
      ),
    onSuccess: ({ queued }) => {
      setWaiting({ runs: finished });
      if (!queued) toast.info("Already looking", { description: "A search is running." });
    },
    onError: (error) => toast.error("Could not start the search", { description: error.message }),
  });

  return {
    start: () => start.mutate(),
    searching: start.isPending || (waiting !== null && !done),
    // Until the run count is known, a new run's end couldn't be told apart from an old one.
    ready: runs.isSuccess,
  };
}

export function useDraftOutreach(applicationId: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (body: { contact_id: string; kind: OutreachKind }) =>
      unwrap(
        api.POST("/api/applications/{application_id}/outreach/draft", {
          params: { path: { application_id: applicationId } },
          body,
        }),
      ),
    onError: (error) => toast.error("Could not draft the message", { description: error.message }),
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.outreachDrafts.all }),
        queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
      ]),
  });
}

export function useSetAlumni() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ contactId, alumni }: { contactId: string; alumni: boolean }) =>
      unwrap(
        api.PATCH("/api/contacts/{contact_id}", {
          params: { path: { contact_id: contactId } },
          body: { alumni },
        }),
      ),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.contacts.all }),
    onError: (error) => toast.error(`Couldn’t update: ${error.message}`),
  });
}

export function useSetCheckIn() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ contactId, day }: { contactId: string; day: string | null }) =>
      unwrap(
        api.PATCH("/api/contacts/{contact_id}", {
          params: { path: { contact_id: contactId } },
          body: { check_in_on: day },
        }),
      ),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: queryKeys.contacts.all }),
    onError: (error) => toast.error(`Couldn’t update: ${error.message}`),
  });
}
