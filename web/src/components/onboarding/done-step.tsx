"use client";

import { CheckIcon } from "lucide-react";
import Link from "next/link";

import { ErrorState } from "@/components/error-state";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import type { Onboarding } from "@/lib/api/types";
import { useOnboarding } from "@/lib/queries/onboarding";

import { STEP } from "./steps";

const ITEMS: { key: keyof Onboarding; label: string; step: number }[] = [
  { key: "resume", label: "Your resume", step: STEP.resume },
  { key: "profile", label: "Your answers", step: STEP.profile },
  { key: "preferences", label: "Your search", step: STEP.preferences },
  { key: "gmail", label: "Gmail", step: STEP.gmail },
  { key: "extension", label: "Browser extension", step: STEP.extension },
];

export function DoneStep({ onGo }: { onGo: (step: number) => void }) {
  const onboarding = useOnboarding();

  if (onboarding.isPending) return <Skeleton className="h-40 w-full" />;
  if (onboarding.isError) {
    return (
      <ErrorState
        title="Couldn’t check your setup."
        error={onboarding.error}
        onRetry={onboarding.refetch}
      />
    );
  }

  const status = onboarding.data;
  const allDone = ITEMS.every((item) => status[item.key]);

  return (
    <div className="space-y-4 text-sm">
      <p>
        {allDone
          ? "You’re all set. Teky will look for jobs and get applications ready for you to check."
          : "You can finish the rest any time. Pick one to go back to it."}
      </p>
      <ul aria-label="Setup checklist" className="divide-y rounded-lg border">
        {ITEMS.map((item) => (
          <li key={item.key} className="flex items-center justify-between gap-4 px-3 py-2">
            {status[item.key] ? (
              <>
                <span>{item.label}</span>
                <span className="flex items-center gap-1 text-emerald-700 dark:text-emerald-400">
                  <CheckIcon aria-hidden className="size-4" />
                  Done
                </span>
              </>
            ) : (
              <>
                <Button
                  type="button"
                  variant="link"
                  className="px-0"
                  onClick={() => onGo(item.step)}
                >
                  {item.label}
                </Button>
                <span className="text-muted-foreground">Not done yet</span>
              </>
            )}
          </li>
        ))}
      </ul>
      <Button asChild>
        <Link href="/review">Go to your review queue</Link>
      </Button>
    </div>
  );
}
