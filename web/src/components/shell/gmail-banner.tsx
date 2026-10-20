"use client";

import { timeAgo } from "@/lib/format";
import { useAppSettings } from "@/lib/queries/settings";

export function GmailBanner() {
  const { data: settings } = useAppSettings();
  const gmail = settings?.gmail;
  if (!gmail?.connected || settings?.demo) return null;

  if (gmail.expired) {
    return (
      <div
        role="status"
        className="border-b border-red-300 bg-red-50 px-4 py-2 text-center text-sm text-red-950 md:px-8 dark:border-red-900 dark:bg-red-950 dark:text-red-50"
      >
        <strong className="font-semibold">Gmail access lapsed</strong> — run{" "}
        <code>teky auth gmail</code> to reconnect. Until then no alerts are read and no email goes
        out.
      </div>
    );
  }
  if (gmail.expires_soon && gmail.expires_at) {
    return (
      <div
        role="status"
        className="border-b border-amber-300 bg-amber-50 px-4 py-2 text-center text-sm text-amber-950 md:px-8 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-50"
      >
        <strong className="font-semibold">Gmail access expires {timeAgo(gmail.expires_at)}</strong>{" "}
        — run <code>teky auth gmail</code> to reconnect.
      </div>
    );
  }
  return null;
}
