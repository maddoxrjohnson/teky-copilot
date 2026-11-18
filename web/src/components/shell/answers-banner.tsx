"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useState, useSyncExternalStore } from "react";

import { Button } from "@/components/ui/button";
import { useAnswerQuestions } from "@/lib/queries/answers";
import { useAppSettings } from "@/lib/queries/settings";

export const ANSWERS_PATH = "/settings/answers";
// The wizard links to the page itself, at its own pace.
const HIDDEN_ON = [ANSWERS_PATH, "/onboarding"];
// Holds the question list's version when dismissed, so newer questions bring the banner back.
const DISMISSED = "teky.answers-banner-dismissed";

const listeners = new Set<() => void>();

function readDismissed(): number {
  try {
    return Number(localStorage.getItem(DISMISSED)) || 0;
  } catch {
    return 0;
  }
}

function writeDismissed(latest: number) {
  try {
    localStorage.setItem(DISMISSED, String(latest));
  } catch {
    // Without storage it comes back on the next page load.
  }
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function AnswersBanner() {
  const pathname = usePathname();
  const { data: settings } = useAppSettings();
  const { data } = useAnswerQuestions({ enabled: settings?.demo === false });
  // Null on the server, which has no storage to agree with.
  const dismissed = useSyncExternalStore(subscribe, readDismissed, () => null);
  const [hidden, setHidden] = useState(false);

  if (!data || settings?.demo !== false || dismissed === null || hidden) return null;
  if (data.unanswered === 0 || dismissed >= data.latest || HIDDEN_ON.includes(pathname))
    return null;

  const count = data.unanswered;
  return (
    <div
      role="status"
      className="border-b border-sky-300 bg-sky-50 px-4 py-2 text-center text-sm text-sky-950 md:px-8 dark:border-sky-800 dark:bg-sky-950 dark:text-sky-50"
    >
      <Link href={ANSWERS_PATH} className="font-medium underline-offset-3 hover:underline">
        {count} {count === 1 ? "question" : "questions"} Teky keeps getting stuck on. Answer{" "}
        {count === 1 ? "it" : "them"} once →
      </Link>
      <Button
        size="xs"
        variant="ghost"
        className="ml-2 align-middle"
        onClick={() => {
          setHidden(true);
          writeDismissed(data.latest);
        }}
      >
        Dismiss
      </Button>
    </div>
  );
}
