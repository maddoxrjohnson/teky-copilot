"use client";

import { Button } from "@/components/ui/button";
import { timeAgo } from "@/lib/format";
import { gmailReads, gmailUse } from "@/lib/gmail";
import { useAppSettings } from "@/lib/queries/settings";

const AMBER =
  "border-b border-amber-300 bg-amber-50 px-4 py-2 text-center text-sm text-amber-950 md:px-8 dark:border-amber-800 dark:bg-amber-950 dark:text-amber-50";
const RED =
  "border-b border-red-300 bg-red-50 px-4 py-2 text-center text-sm text-red-950 md:px-8 dark:border-red-900 dark:bg-red-950 dark:text-red-50";

function ConnectLink({ href, children }: { href: string; children: string }) {
  return (
    <Button size="xs" variant="outline" className="ml-2 align-middle" asChild>
      <a href={href}>{children}</a>
    </Button>
  );
}

export function GmailBanner() {
  const { data: settings } = useAppSettings();
  if (!settings || settings.demo) return null;
  const { gmail, alert_emails: alerts } = settings;

  if (!gmail.connected) {
    return (
      <div role="status" className={AMBER}>
        <strong className="font-semibold">Gmail isn’t connected</strong> — Teky {gmailUse(alerts)}.
        <ConnectLink href={gmail.connect_url}>Connect Gmail</ConnectLink>
      </div>
    );
  }
  if (gmail.expired) {
    return (
      <div role="status" className={RED}>
        <strong className="font-semibold">Gmail access lapsed</strong> — until you reconnect, Teky
        can’t read {gmailReads(alerts)}, and no email goes out.
        <ConnectLink href={gmail.connect_url}>Reconnect Gmail</ConnectLink>
      </div>
    );
  }
  if (gmail.expires_soon && gmail.expires_at) {
    return (
      <div role="status" className={AMBER}>
        <strong className="font-semibold">Gmail access expires {timeAgo(gmail.expires_at)}</strong>{" "}
        — reconnect to keep it working.
        <ConnectLink href={gmail.connect_url}>Reconnect Gmail</ConnectLink>
      </div>
    );
  }
  return null;
}
