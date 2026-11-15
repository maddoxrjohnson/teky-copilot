"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import type { Preferences } from "@/lib/api/types";
import { tailoringReadiness } from "@/lib/master-resume";
import { useOnboarding, useSaveOnboardingPreferences } from "@/lib/queries/onboarding";
import { useMasterResume } from "@/lib/queries/resume";
import { preferencesQuery, useAppSettings, usePreferences } from "@/lib/queries/settings";

type Mode = Preferences["resume_mode"];

const DESCRIBED: Record<Mode, string> = {
  as_is: "Your uploaded PDF, sent as it is",
  tailored: "A resume tailored to each job from your master resume",
};

const UPLOAD_HREF = "/onboarding?step=resume";

// With no master yet, the master is only written once "Check what Teky read" is saved.
function UploadLink({ thenCheck }: { thenCheck: boolean }) {
  return (
    <>
      {" "}
      {thenCheck
        ? "Upload it on the first step of setup, then save the next step, Check what Teky read."
        : "Upload it on the first step of setup; you don’t need to go past the upload."}{" "}
      <Link href={UPLOAD_HREF} className="font-medium underline underline-offset-3">
        Upload your resume
      </Link>
    </>
  );
}

export function ResumeModeCard() {
  const preferences = usePreferences();
  const settings = useAppSettings();
  const onboarding = useOnboarding();
  const master = useMasterResume();
  const noMaster = master.error instanceof ApiError && master.error.status === 404;
  // Like the preferences card: no controls until the settings say this isn't the demo.
  const canEdit = settings.isSuccess && !settings.data.demo;
  const missing =
    preferences.error instanceof ApiError && preferences.error.code === "preferences_missing";
  const waitingForPdf =
    preferences.data?.resume_mode === "as_is" && onboarding.data?.resume_pdf === false;

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Resume</h2>
        </CardTitle>
        <CardDescription>What Teky sends with each application.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {preferences.data ? (
          <>
            {waitingForPdf ? (
              // Onboarding can choose this before any PDF is uploaded.
              <p>
                <span className="font-medium">
                  Your uploaded PDF, but none is uploaded yet, so applications are waiting for one.
                </span>
                {canEdit ? <UploadLink thenCheck={noMaster} /> : null}
              </p>
            ) : (
              <p>
                <span className="text-muted-foreground">Now: </span>
                <span className="font-medium">{DESCRIBED[preferences.data.resume_mode]}</span>
              </p>
            )}
            {/* Saving the preferences re-makes nothing: the mode is read when a resume is made. */}
            <p className="text-muted-foreground">
              This applies to resumes Teky makes from now on, including for applications still
              waiting for one; resumes already made stay as they are.
              {canEdit
                ? " A single application can still be switched on its own page, and keeps that choice."
                : null}
            </p>
            {settings.isPending ? (
              <Skeleton className="h-8 w-48" />
            ) : canEdit ? (
              <SwitchMode current={preferences.data.resume_mode} uploadShown={waitingForPdf} />
            ) : null}
          </>
        ) : preferences.isPending ? (
          <div className="space-y-2" aria-busy="true" aria-label="Loading">
            <Skeleton className="h-4 w-2/3" />
            <Skeleton className="h-4 w-1/2" />
          </div>
        ) : missing ? (
          canEdit ? (
            <p className="text-muted-foreground">
              Until search preferences are saved, Teky tailors each resume.
            </p>
          ) : null
        ) : (
          // The preferences card above reports the error.
          <p className="text-muted-foreground">Shown once the search preferences load.</p>
        )}
      </CardContent>
    </Card>
  );
}

function SwitchMode({ current, uploadShown }: { current: Mode; uploadShown: boolean }) {
  const target: Mode = current === "as_is" ? "tailored" : "as_is";
  const blocker = useBlocker(target);
  const queryClient = useQueryClient();
  const save = useSaveOnboardingPreferences();
  const switchMode = useMutation({
    // Built from a fresh read, so edits saved elsewhere since this page loaded aren't undone.
    mutationFn: async (mode: Mode) => {
      const fresh = await queryClient.fetchQuery({ ...preferencesQuery, staleTime: 0 });
      return save.mutateAsync({ ...fresh, resume_mode: mode });
    },
    onSuccess: (saved) =>
      toast.success(
        saved.resume_mode === "tailored"
          ? "Resumes will be tailored to each job"
          : "Resumes will be your uploaded PDF",
      ),
  });

  return (
    <div className="space-y-2">
      <Button
        size="sm"
        variant="outline"
        disabled={blocker !== null || switchMode.isPending}
        onClick={() => switchMode.mutate(target)}
      >
        {switchMode.isPending
          ? "Switching…"
          : target === "tailored"
            ? "Switch to tailored resumes"
            : "Switch to your uploaded PDF"}
      </Button>
      {blocker && blocker !== "checking" ? (
        <p className="text-muted-foreground">
          {blocker.reason}
          {blocker.link === "upload" || blocker.link === "upload-check" ? (
            // The warning above already links the upload.
            uploadShown ? null : (
              <UploadLink thenCheck={blocker.link === "upload-check"} />
            )
          ) : blocker.link ? (
            <>
              {" "}
              <Link href={blocker.link.href} className="font-medium underline underline-offset-3">
                {blocker.link.label}
              </Link>
            </>
          ) : null}
        </p>
      ) : null}
      {switchMode.isError ? (
        <p role="alert" className="text-destructive">
          {switchMode.error.message}
        </p>
      ) : null}
    </div>
  );
}

type Blocker =
  | "checking"
  | {
      reason: string;
      link: "upload" | "upload-check" | { href: string; label: string } | null;
    };

/** Why switching to this mode isn't possible yet, or null when it is. */
function useBlocker(target: Mode): Blocker | null {
  const master = useMasterResume();
  const onboarding = useOnboarding();

  if (target === "tailored") {
    // Data wins over a failed background refetch.
    if (master.data) {
      const ready = tailoringReadiness(master.data);
      if (ready.ok) return null;
      // A master with no jobs has nothing the builder can add detail to, so no link.
      const link = ready.roleId
        ? {
            href: `/resume/build?role=${encodeURIComponent(ready.roleId)}`,
            label: "Add more detail",
          }
        : null;
      return { reason: `${ready.reason}.`, link };
    }
    if (master.isPending) return "checking";
    // The builder can't start without a master; the upload makes one.
    if (master.error instanceof ApiError && master.error.status === 404) {
      return { reason: "You have no master resume yet.", link: "upload-check" };
    }
    return {
      reason: `Couldn’t read your master resume: ${master.error?.message ?? "unknown error"}`,
      link: null,
    };
  }

  if (onboarding.data) {
    if (onboarding.data.resume_pdf) return null;
    return { reason: "No resume PDF is uploaded yet.", link: "upload" };
  }
  if (onboarding.isPending) return "checking";
  return {
    reason: `Couldn’t check for your uploaded PDF: ${onboarding.error?.message ?? "unknown error"}`,
    link: null,
  };
}
