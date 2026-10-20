"use client";

import { useAppSettings } from "@/lib/queries/settings";

export function DemoBanner() {
  const { data: settings } = useAppSettings();
  if (!settings?.demo) return null;

  return (
    <div
      role="status"
      className="border-b border-amber-300 bg-amber-50 px-4 py-2 text-center text-sm text-amber-950 md:px-8 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-50"
    >
      <strong className="font-semibold">Demo mode.</strong> Everything here is fictional, and
      nothing is emailed, submitted or sent to a model. Click around freely.
    </div>
  );
}
