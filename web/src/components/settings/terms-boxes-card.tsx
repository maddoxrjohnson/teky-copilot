"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import { useSaveOnboardingPreferences } from "@/lib/queries/onboarding";
import { preferencesQuery, useAppSettings, usePreferences } from "@/lib/queries/settings";

export function TermsBoxesCard() {
  const preferences = usePreferences();
  const settings = useAppSettings();
  const canEdit = settings.isSuccess && !settings.data.demo;
  const queryClient = useQueryClient();
  const save = useSaveOnboardingPreferences();
  const toggle = useMutation({
    // Built from a fresh read, so edits saved elsewhere since this page loaded aren't undone.
    mutationFn: async (on: boolean) => {
      const fresh = await queryClient.fetchQuery({ ...preferencesQuery, staleTime: 0 });
      return save.mutateAsync({ ...fresh, tick_terms_boxes: on });
    },
    onSuccess: (saved) =>
      toast.success(
        saved.tick_terms_boxes
          ? "Teky will tick plain terms boxes for you"
          : "Teky will stop on terms boxes",
      ),
  });
  const on = preferences.data?.tick_terms_boxes ?? false;
  const missing =
    preferences.error instanceof ApiError && preferences.error.code === "preferences_missing";

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Terms boxes</h2>
        </CardTitle>
        <CardDescription>
          Boxes like “I accept the terms and conditions for submitting an application” or “I accept
          the privacy policy”, plain statements that the information in your application is true,
          and the box letting the company process your answers to its demographic survey.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {preferences.data ? (
          <>
            <p className="text-muted-foreground">
              {on
                ? "Teky ticks these plain boxes, agrees that the information in your application is true, consents to the company alone processing your demographic survey answers, and you review them before you submit. Boxes about text messages, recordings, background checks, arbitration, authorizations or liability releases, or certifying anything else about you still stop."
                : "Teky stops on each terms box and asks you to answer it before it goes on with the form."}{" "}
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
                Tick plain terms and privacy-policy boxes, and agree that my application is true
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
            Until search preferences are saved, Teky stops on each terms box.
          </p>
        ) : (
          // The preferences card above reports the error.
          <p className="text-muted-foreground">Shown once the search preferences load.</p>
        )}
      </CardContent>
    </Card>
  );
}
