import {
  skipToken,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef } from "react";
import { toast } from "sonner";

import { ApiError, api, apiUrl, unwrap } from "@/lib/api/client";
import type {
  AnswerEdit,
  Application,
  ApplicationCreate,
  ApplicationOutcome,
  ApplicationExists,
  InterviewKind,
  PreparedForm,
  Propagated,
  QueryOf,
  ResumeMode,
} from "@/lib/api/types";
import { WITH_A_PERSON } from "@/lib/application-actions";

import { queryKeys } from "./keys";

/**
 * Refresh everything a change to one application shows up in: its page, its form, the lists,
 * the review queue (and the sidebar count), the timeline and the stats.
 */
export function invalidateApplication(queryClient: QueryClient, id: string) {
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: queryKeys.applications.detail(id) }),
    queryClient.invalidateQueries({ queryKey: queryKeys.applications.prepared(id) }),
    queryClient.invalidateQueries({ queryKey: queryKeys.applications.lists }),
    queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
    queryClient.invalidateQueries({ queryKey: queryKeys.events.all }),
    queryClient.invalidateQueries({ queryKey: queryKeys.analytics.all }),
  ]);
}

/** The forms an answer was copied onto changed, so their pages must read them again. */
export function invalidateCopiedTo(queryClient: QueryClient, propagated: Propagated) {
  const ids = new Set(propagated.filled.map((f) => f.application_id));
  for (const id of ids) void invalidateApplication(queryClient, id);
  void queryClient.invalidateQueries({ queryKey: queryKeys.openQuestions });
}

export function useApplications(query: QueryOf<"/api/applications"> = {}) {
  return useQuery({
    queryKey: queryKeys.applications.list(query),
    queryFn: ({ signal }) => unwrap(api.GET("/api/applications", { params: { query }, signal })),
    placeholderData: (previous) => previous,
  });
}

const POLL_MS = 5_000;
// Tailoring or filling in a form takes minutes. Past this, a job the worker never picked up
// stops the polling; refocusing the window still refreshes the page.
const GIVE_UP_MS = 15 * 60_000;

/** Work queued from the dashboard that the worker runs later, after the API has answered. */
export type QueuedWork = {
  kind: "tailor" | "prepare" | "handoff";
  /** The application's updated_at when it was queued. */
  since: string;
};

/** Whether Teky is still working on the application, so its page should keep checking. */
export function isWorking(application: Application, work: QueuedWork | null) {
  const { channel, status } = application;
  // An approved copilot application waits on the user, not the worker.
  if (channel === "ats" && (status === "approved" || status === "submitting")) return true;
  if (!work) return false;
  // Handing off sets handed_off_at right away; what's worth waiting for is the submit.
  if (work.kind === "handoff") return WITH_A_PERSON.includes(status);
  // A freshly tailored ATS application has its form filled in next.
  if (channel === "ats" && status === "tailored") return true;
  return application.updated_at === work.since;
}

function trackWork(queryClient: QueryClient, id: string, kind: QueuedWork["kind"], since?: string) {
  const application = queryClient.getQueryData<Application>(queryKeys.applications.detail(id));
  const from = since ?? application?.updated_at;
  if (!from) return;
  queryClient.setQueryData<QueuedWork>(queryKeys.queuedWork(id), { kind, since: from });
}

/** The work this page is waiting on for the application, or null once it has settled. */
export function useQueuedWork(id: string) {
  const work = useQuery<QueuedWork | null>({
    queryKey: queryKeys.queuedWork(id),
    queryFn: skipToken,
  });
  return work.data ?? null;
}

export function useApplication(id: string) {
  const queryClient = useQueryClient();
  const work = useQueuedWork(id);
  const query = useQuery({
    queryKey: queryKeys.applications.detail(id),
    queryFn: ({ signal }) =>
      unwrap(
        api.GET("/api/applications/{application_id}", {
          params: { path: { application_id: id } },
          signal,
        }),
      ),
    refetchInterval: (latest) =>
      latest.state.data && isWorking(latest.state.data, work) ? POLL_MS : false,
  });
  const application = query.data;
  const settled = application !== undefined && work !== null && !isWorking(application, work);

  useEffect(() => {
    if (!work) return;
    const forget = () => {
      queryClient.setQueryData<QueuedWork | null>(queryKeys.queuedWork(id), (current) =>
        current === work ? null : current,
      );
    };
    if (settled) {
      forget();
      return;
    }
    const timer = setTimeout(forget, GIVE_UP_MS);
    return () => clearTimeout(timer);
  }, [work, settled, id, queryClient]);

  // The worker moves the form, the review and the timeline along with the application, so
  // when a poll (or a refocus) brings back a changed application, fetch those again too.
  const updatedAt = application?.updated_at;
  const seen = useRef(updatedAt);
  useEffect(() => {
    if (updatedAt === undefined) return;
    const changed = seen.current !== undefined && seen.current !== updatedAt;
    seen.current = updatedAt;
    if (!changed) return;
    void Promise.all([
      queryClient.invalidateQueries({ queryKey: queryKeys.applications.prepared(id) }),
      queryClient.invalidateQueries({ queryKey: queryKeys.applications.lists }),
      queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
      queryClient.invalidateQueries({ queryKey: queryKeys.events.all }),
    ]);
  }, [updatedAt, id, queryClient]);

  return query;
}

export function useCreateApplication() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (body: ApplicationCreate) => unwrap(api.POST("/api/applications", { body })),
    onSettled: () =>
      Promise.all([
        queryClient.invalidateQueries({ queryKey: queryKeys.applications.all }),
        // A new application can land straight in the review queue.
        queryClient.invalidateQueries({ queryKey: queryKeys.reviewItems.all }),
      ]),
  });
}

/**
 * Whether a create failed because the job already has an application, and which one. The id is
 * missing only when two creates raced.
 */
export function applicationConflict(error: unknown): { existingId: string | null } | null {
  if (!(error instanceof ApiError) || error.status !== 409) return null;
  const body = error.body as Partial<ApplicationExists> | null;
  return { existingId: body?.application_id ?? null };
}

type QueueToasts = {
  queued: [title: string, description: string];
  alreadyQueued: [title: string, description: string];
  error: string;
};

// The three "queue some work" actions only differ in the request and the words.
function useQueueWork(
  kind: QueuedWork["kind"],
  post: (id: string) => Promise<{ queued: boolean }>,
  toasts: QueueToasts,
) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: post,
    onSuccess: ({ queued }, id) => {
      trackWork(queryClient, id, kind);
      const [title, description] = queued ? toasts.queued : toasts.alreadyQueued;
      if (queued) toast.success(title, { description });
      else toast.info(title, { description });
    },
    onError: (error) => toast.error(toasts.error, { description: error.message }),
    onSettled: (_data, _error, id) => invalidateApplication(queryClient, id),
  });
}

export function useTailorApplication() {
  return useQueueWork(
    "tailor",
    (id) =>
      unwrap(
        api.POST("/api/applications/{application_id}/tailor", {
          params: { path: { application_id: id } },
        }),
      ),
    {
      queued: ["Re-tailoring queued", "This takes a few minutes."],
      alreadyQueued: ["Already queued", "A tailoring run is waiting to start."],
      error: "Could not re-tailor",
    },
  );
}

/** Pick this application's resume; null follows the preferences. A change remakes it. */
export function useSetResumeMode() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: ({ id, mode }: { id: string; mode: ResumeMode | null }) =>
      unwrap(
        api.PUT("/api/applications/{application_id}/resume-mode", {
          params: { path: { application_id: id } },
          body: { mode },
        }),
      ),
    onSuccess: ({ queued, effective_mode, updated_at }, { id }) => {
      if (queued) {
        // Saving the choice already changed the application; the new resume changes it again.
        trackWork(queryClient, id, "tailor", updated_at);
        const title =
          effective_mode === "as_is" ? "Switching to your resume" : "Re-tailoring queued";
        toast.success(title, { description: "This takes a moment." });
      } else {
        toast.info("Resume choice saved", {
          description: "The resume attached already matches, or a run is waiting to start.",
        });
      }
    },
    onError: (error) => toast.error("Could not switch the resume", { description: error.message }),
    onSettled: (_data, _error, { id }) => invalidateApplication(queryClient, id),
  });
}

/** The filled-in form, or null when it hasn't been prepared yet. */
export function usePreparedForm(id: string) {
  return useQuery({
    queryKey: queryKeys.applications.prepared(id),
    queryFn: async ({ signal }): Promise<PreparedForm | null> => {
      try {
        return await unwrap(
          api.GET("/api/applications/{application_id}/prepared", {
            params: { path: { application_id: id } },
            signal,
          }),
        );
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
      }
    },
  });
}

export function screenshotUrl(id: string, which: "prepared" | "final", version: string) {
  // The version busts the browser cache when the form is prepared again.
  return apiUrl(`/api/applications/${id}/screenshots/${which}?v=${encodeURIComponent(version)}`);
}

const editAnswersKey = (id: string) => ["applications", "edit-answers", id] as const;

export function useEditAnswers(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationKey: editAnswersKey(id),
    mutationFn: (answers: AnswerEdit[]) =>
      unwrap(
        api.PATCH("/api/applications/{application_id}/answers", {
          params: { path: { application_id: id } },
          body: { answers },
        }),
      ),
    onSuccess: (form, answers) => {
      queryClient.setQueryData(queryKeys.applications.prepared(id), form);
      toast.success("Answer saved");
      if (form.propagated) invalidateCopiedTo(queryClient, form.propagated);
      if (answers.some((answer) => answer.remember)) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.answers });
        // The profile page saves the whole answer bank back, so it must see the new entry.
        void queryClient.invalidateQueries({ queryKey: queryKeys.profile });
      }
      // Likewise the resume editor saves the whole master resume back, school start included.
      if (answers.some((answer) => answer.save_to_records)) {
        void queryClient.invalidateQueries({ queryKey: queryKeys.resume.master });
      }
    },
    // The queue shows how many questions are still open, and the timeline records the edit.
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

/** Where the latest edit saved on this form since `since` (ms) was copied to, or null. */
export function useLastPropagated(id: string, since: number): Propagated | null {
  const done = useMutationState({
    filters: {
      mutationKey: editAnswersKey(id),
      status: "success",
      // Finished edits stay cached for minutes; one from an earlier visit isn't news.
      predicate: (mutation) => mutation.state.submittedAt >= since,
    },
    select: (mutation) => (mutation.state.data as PreparedForm | undefined)?.propagated,
  });
  return done.at(-1) ?? null;
}

export function usePrepareApplication() {
  return useQueueWork(
    "prepare",
    (id) =>
      unwrap(
        api.POST("/api/applications/{application_id}/prepare", {
          params: { path: { application_id: id } },
        }),
      ),
    {
      queued: ["Filling in the form", "This takes a minute or two."],
      alreadyQueued: ["Already queued", "The form is waiting to be filled in."],
      error: "Could not prepare the form",
    },
  );
}

export function useRecordOutcome(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (outcome: ApplicationOutcome) =>
      unwrap(
        api.PATCH("/api/applications/{application_id}/outcome", {
          params: { path: { application_id: id } },
          body: { outcome },
        }),
      ),
    onSuccess: (application) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      toast.success("Outcome saved");
    },
    onError: (error) => toast.error("Could not save the outcome", { description: error.message }),
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

/** A stage of interviewing recorded by hand: an online assessment, a phone screen, and so on. */
export function useRecordInterview(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (kind: InterviewKind) =>
      unwrap(
        api.POST("/api/applications/{application_id}/interviews", {
          params: { path: { application_id: id } },
          body: { kind },
        }),
      ),
    onSuccess: (application) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      toast.success("Interview stage recorded");
    },
    onError: (error) =>
      toast.error("Could not record the interview", { description: error.message }),
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

/** Open the reviewed form, filled in, in a window on the user's screen for them to finish. */
export function useHandoffApplication() {
  return useQueueWork(
    "handoff",
    (id) =>
      unwrap(
        api.POST("/api/applications/{application_id}/handoff", {
          params: { path: { application_id: id } },
        }),
      ),
    {
      queued: [
        "Opening a window on your screen",
        "Solve the CAPTCHA and click submit there. Teky never submits it for you.",
      ],
      alreadyQueued: ["A window is already open", "Look for it on your taskbar."],
      error: "Could not open a window",
    },
  );
}

/** Hand a stuck form to the Chrome extension, to finish in the user's own browser. The caller
 * opens a blank tab in the click itself (a tab opened after the request returns is blocked as a
 * popup); it's pointed at the posting once the form is handed over, or closed if that fails. */
export function useFinishInChrome(id: string) {
  const queryClient = useQueryClient();

  // The tab rides along as the mutation's variables for onSuccess and onError.
  return useMutation<Application, Error, Window | null>({
    mutationFn: () =>
      unwrap(
        api.POST("/api/applications/{application_id}/chrome", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: (application, tab) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      if (tab) {
        tab.location.href = application.job.apply_url;
        toast.success("Opened the posting in a new tab", {
          description:
            "Click the Teky extension there to fill it. Solve the CAPTCHA and submit there yourself.",
        });
        return;
      }
      toast.success("Ready in your Chrome", {
        description:
          "Open the posting in Chrome and click the Teky extension to fill it. Solve the CAPTCHA and submit there yourself.",
      });
    },
    onError: (error, tab) => {
      tab?.close();
      toast.error("Could not send it to Chrome", { description: error.message });
    },
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

/** Undo useFinishInChrome when the extension can't finish it either, so Teky's window can. */
export function useTakeBackFromChrome(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () =>
      unwrap(
        api.DELETE("/api/applications/{application_id}/chrome", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: (application) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      toast.success("Back with Teky", {
        description: "Fill the form in again, or finish it yourself.",
      });
    },
    onError: (error) => toast.error("Could not take it back", { description: error.message }),
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

/** Turn a practice run into a real application, which review can then approve. */
export function useMakeApplicationReal(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/applications/{application_id}/make-real", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: (application) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      toast.success("It's a real application now");
    },
    onError: (error) => toast.error("Could not make it real", { description: error.message }),
    // It moves from the practice list to the real one and joins the review queue.
    onSettled: () => invalidateApplication(queryClient, id),
  });
}

/** Take an application back; Teky never counts a withdrawn one against applying again. */
export function useWithdrawApplication(id: string) {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: () =>
      unwrap(
        api.POST("/api/applications/{application_id}/withdraw", {
          params: { path: { application_id: id } },
        }),
      ),
    onSuccess: (application) => {
      queryClient.setQueryData(queryKeys.applications.detail(id), application);
      toast.success("Application withdrawn");
    },
    onError: (error) => toast.error("Could not withdraw it", { description: error.message }),
    // A withdrawn application's open review closes with it.
    onSettled: () => invalidateApplication(queryClient, id),
  });
}
