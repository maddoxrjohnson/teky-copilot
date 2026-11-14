"use client";

import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { Skeleton } from "@/components/ui/skeleton";
import type { Onboarding, ResumeImport } from "@/lib/api/types";
import { useOnboarding } from "@/lib/queries/onboarding";
import { useMasterResume, useResumeImport } from "@/lib/queries/resume";
import { cn } from "@/lib/utils";

import { PreferencesStep } from "./preferences-step";
import { ProfileStep } from "./profile-step";
import { ResumeStep } from "./resume-step";
import { ReviewStep } from "./review-step";

const STEPS = ["Your resume", "Check what Teky read", "A few questions", "What you’re looking for"];
const LAST = STEPS.length;

/** Where to open: the first step that isn't done yet, or the last one when all are. */
export function firstUnfinishedStep(
  onboarding: Onboarding,
  imported: ResumeImport | undefined,
  hasMaster: boolean,
): number {
  if (!hasMaster) return imported?.status === "ready" ? 2 : 1;
  if (!onboarding.profile) return 3;
  return LAST;
}

export function OnboardingWizard() {
  const onboarding = useOnboarding();
  const imported = useResumeImport();
  const master = useMasterResume();
  const [chosen, setChosen] = useState<number | null>(null);
  // Set by an upload in this visit, so the review shows the new draft over an older saved resume.
  const [freshUpload, setFreshUpload] = useState(false);
  const heading = useRef<HTMLHeadingElement>(null);
  // Counts moves between steps, so focus follows a move but not the first load.
  const [moves, setMoves] = useState(0);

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
    setChosen(firstUnfinishedStep(onboarding.data, imported.data, master.isSuccess));
    return null;
  }

  const step = chosen;
  const status = onboarding.data;
  const done = Boolean(status?.resume && status.profile && status.preferences);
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

      {step === LAST && done ? (
        <p role="note" className="bg-muted/50 rounded-lg border px-3 py-2 text-sm">
          You’re set up so far: your resume, your answers and your search are saved. You can go back
          to any step to change it.
        </p>
      ) : null}

      <section aria-labelledby="onboarding-step-title" className="space-y-4">
        <h2
          id="onboarding-step-title"
          ref={heading}
          tabIndex={-1}
          className="text-lg font-semibold outline-none"
        >
          Step {step} of {LAST}: {STEPS[step - 1]}
        </h2>
        {step === 1 ? (
          <ResumeStep
            onNext={() => go(2)}
            onKeep={() => go(3)}
            onUploaded={() => setFreshUpload(true)}
          />
        ) : step === 2 ? (
          <ReviewStep
            preferDraft={freshUpload}
            onNext={() => {
              setFreshUpload(false);
              go(3);
            }}
            onBack={() => go(1)}
          />
        ) : step === 3 ? (
          <ProfileStep onNext={() => go(4)} onBack={() => go(2)} />
        ) : (
          <PreferencesStep
            onNext={() => {
              toast.success("Your search is saved");
              go(LAST);
            }}
            onBack={() => go(3)}
          />
        )}
      </section>
    </div>
  );
}
