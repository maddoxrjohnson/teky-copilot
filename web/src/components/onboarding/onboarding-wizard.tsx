"use client";

import { useSearchParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import type { Onboarding, ResumeImport } from "@/lib/api/types";
import { useOnboarding } from "@/lib/queries/onboarding";
import { useMasterResume, useResumeImport } from "@/lib/queries/resume";
import { cn } from "@/lib/utils";

import { DoneStep } from "./done-step";
import { ExtensionStep } from "./extension-step";
import { GmailStep } from "./gmail-step";
import { PreferencesStep } from "./preferences-step";
import { ProfileStep } from "./profile-step";
import { ResumeStep } from "./resume-step";
import { ReviewStep } from "./review-step";
import { RolesStep } from "./roles-step";
import { STEP, STEPS } from "./steps";

const LAST = STEPS.length;

/** A read upload he hasn't checked yet, which wins over an older saved resume. */
function unreviewed(imported: ResumeImport | undefined) {
  return imported?.status === "ready" && !imported.confirmed;
}

/** Where to open: the first step that isn't done yet, or the last one when all are. The per-role
 * step is optional, so it never stops there. */
export function firstUnfinishedStep(
  onboarding: Onboarding,
  imported: ResumeImport | undefined,
  hasMaster: boolean,
): number {
  if (unreviewed(imported)) return STEP.review;
  if (!hasMaster) return imported?.status === "ready" ? STEP.review : STEP.resume;
  if (!onboarding.profile) return STEP.profile;
  if (!onboarding.preferences) return STEP.preferences;
  if (!onboarding.gmail) return STEP.gmail;
  if (!onboarding.extension) return STEP.extension;
  return STEP.done;
}

/** ?step=resume opens the upload, e.g. from Settings, without walking a finished setup again. */
function linkedStep(step: string | null): number | null {
  return step === "resume" ? STEP.resume : null;
}

/** Google's consent sends the browser back here with ?gmail=connected. */
function useGmailConnectedToast() {
  useEffect(() => {
    const url = new URL(window.location.href);
    if (url.searchParams.get("gmail") !== "connected") return;
    toast.success("Gmail is connected");
    url.searchParams.delete("gmail");
    // So a reload doesn't say it again.
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  }, []);
}

export function OnboardingWizard() {
  const onboarding = useOnboarding();
  const imported = useResumeImport();
  const master = useMasterResume();
  // From the router, not window.location: a client-side link renders this before the address changes.
  const linked = linkedStep(useSearchParams().get("step"));
  const [chosen, setChosen] = useState<number | null>(null);
  // Set by an upload in this visit, or one found unchecked on load, so the review shows the new
  // draft over an older saved resume.
  const [freshUpload, setFreshUpload] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  // Counts moves between steps, so focus follows a move but not the first load.
  const [moves, setMoves] = useState(0);
  useGmailConnectedToast();

  useEffect(() => {
    if (moves > 0) heading.current?.focus();
  }, [moves]);

  if (chosen === null) {
    if (onboarding.isError) {
      return (
        <ErrorState
          title="Couldn’t check your setup."
          error={onboarding.error}
          onRetry={onboarding.refetch}
        />
      );
    }
    // A failed import check only means there is no draft to start from.
    if (onboarding.isPending || imported.isPending || master.isPending) {
      return <Skeleton className="h-60 w-full max-w-3xl" />;
    }
    // Picked once: the steps refetch these queries, which must not move him or blank the page.
    setChosen(linked ?? firstUnfinishedStep(onboarding.data, imported.data, master.isSuccess));
    setFreshUpload(unreviewed(imported.data));
    return null;
  }

  const step = chosen;
  const go = (next: number) => {
    setChosen(next);
    setMoves((count) => count + 1);
  };

  return (
    <div className="max-w-3xl space-y-6">
      <nav aria-label="Setup steps">
        <ol className="flex flex-wrap gap-2 text-sm">
          {STEPS.map((title, i) => {
            const number = i + 1;
            const current = number === step;
            return (
              <li key={title}>
                {number < step ? (
                  <button
                    type="button"
                    onClick={() => go(number)}
                    className="hover:bg-muted rounded-lg border px-3 py-1.5"
                  >
                    {number}. {title}
                  </button>
                ) : (
                  <span
                    aria-current={current ? "step" : undefined}
                    className={cn(
                      "inline-block rounded-lg border px-3 py-1.5",
                      current ? "bg-primary text-primary-foreground border-primary" : "opacity-60",
                    )}
                  >
                    {number}. {title}
                  </span>
                )}
              </li>
            );
          })}
        </ol>
      </nav>

      <section aria-labelledby="onboarding-step-title" className="space-y-4">
        <h2
          id="onboarding-step-title"
          ref={heading}
          tabIndex={-1}
          className="text-lg font-semibold outline-none"
        >
          Step {step} of {LAST}: {STEPS[step - 1]}
        </h2>
        {step === STEP.resume ? (
          <ResumeStep
            onNext={() => go(STEP.review)}
            onKeep={() => go(STEP.roles)}
            onUploaded={() => setFreshUpload(true)}
          />
        ) : step === STEP.review ? (
          <ReviewStep
            preferDraft={freshUpload}
            onNext={() => {
              setFreshUpload(false);
              go(STEP.roles);
            }}
            onBack={() => go(STEP.resume)}
          />
        ) : step === STEP.roles ? (
          <RolesStep onNext={() => go(STEP.profile)} onBack={() => go(STEP.review)} />
        ) : step === STEP.profile ? (
          <ProfileStep onNext={() => go(STEP.preferences)} onBack={() => go(STEP.roles)} />
        ) : step === STEP.preferences ? (
          <PreferencesStep
            onNext={() => {
              toast.success("Your search is saved");
              go(STEP.gmail);
            }}
            onBack={() => go(STEP.profile)}
          />
        ) : step === STEP.gmail ? (
          <GmailStep onNext={() => go(STEP.extension)} onBack={() => go(STEP.preferences)} />
        ) : step === STEP.extension ? (
          <ExtensionStep onNext={() => go(STEP.done)} onBack={() => go(STEP.gmail)} />
        ) : (
          <DoneStep onGo={go} />
        )}
      </section>
    </div>
  );
}
