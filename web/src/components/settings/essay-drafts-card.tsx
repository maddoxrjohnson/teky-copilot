"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import { useSaveOnboardingPreferences } from "@/lib/queries/onboarding";
import { preferencesQuery, useAppSettings, usePreferences } from "@/lib/queries/settings";

export function EssayDraftsCard() {
  const preferences = usePreferences();
  const settings = useAppSettings();
  const canEdit = settings.isSuccess && !settings.data.demo;
  const queryClient = useQueryClient();
  const save = useSaveOnboardingPreferences();
  const toggle = useMutation({
    // Built from a fresh read, so edits saved elsewhere since this page loaded aren't undone.
    mutationFn: async (on: boolean) => {
      const fresh = await queryClient.fetchQuery({ ...preferencesQuery, staleTime: 0 });
      return save.mutateAsync({ ...fresh, fill_essay_drafts: on });
    },
    onSuccess: (saved) =>
      toast.success(
        saved.fill_essay_drafts
          ? "Teky will fill its essay drafts for you to check"
          : "Teky will stop on essay questions",
      ),
  });
  const on = preferences.data?.fill_essay_drafts ?? false;
  const missing =
    preferences.error instanceof ApiError && preferences.error.code === "preferences_missing";

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Essay questions</h2>
        </CardTitle>
        <CardDescription>
          Questions like “Why do you want to work here?” that Teky drafts from your resume and the
          posting.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {preferences.data ? (
          <>
            <p className="text-muted-foreground">
              {on
                ? "Teky fills in its drafts and flags each one on the form for you to check before you approve. Questions with set answers, like dates, yes or no, or work authorization, still stop when Teky isn’t sure, and so does a draft Teky has real doubts about."
                : "Teky stops on each draft and asks you to check it before it goes on with the form."}{" "}
              Applications already prepared keep what they had.
            </p>
            {settings.isPending ? (
              <Skeleton className="h-5 w-56" />
            ) : canEdit ? (
              <label className="flex items-center gap-2">
                <input
                  type="checkbox"
                  checked={toggle.isPending ? toggle.variables : on}
                  disabled={toggle.isPending}
                  onChange={(event) => toggle.mutate(event.target.checked)}
                  className="accent-primary size-4"
                />
                Fill essay drafts for me to check
              </label>
            ) : null}
            {toggle.isError ? (
              <p role="alert" className="text-destructive">
                {toggle.error.message}
              </p>
            ) : null}
          </>
        ) : preferences.isPending ? (
          <div className="space-y-2" aria-busy="true" aria-label="Loading">
            <Skeleton className="h-4 w-2/3" />
          </div>
        ) : missing ? (
          <p className="text-muted-foreground">
            Until search preferences are saved, Teky stops on each essay draft.
          </p>
        ) : (
          // The preferences card above reports the error.
          <p className="text-muted-foreground">Shown once the search preferences load.</p>
        )}
      </CardContent>
    </Card>
  );
}
