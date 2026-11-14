"use client";

import { CheckIcon } from "lucide-react";

import { ErrorState } from "@/components/error-state";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { timeAgo } from "@/lib/format";
import { gmailReads } from "@/lib/gmail";
import { useAppSettings } from "@/lib/queries/settings";

import { SkipActions } from "./fields";

/** Google's consent comes back to the wizard rather than Settings. */
function connectHref(connectUrl: string) {
  const url = new URL(connectUrl, window.location.href);
  url.searchParams.set("then", "onboarding");
  return url.toString();
}

export function GmailStep({ onNext, onBack }: { onNext: () => void; onBack: () => void }) {
  const settings = useAppSettings();

  if (settings.isPending) return <Skeleton className="h-40 w-full" />;
  if (settings.isError) {
    return (
      <div className="space-y-4">
        <ErrorState
          title="Couldn’t check Gmail."
          error={settings.error}
          onRetry={settings.refetch}
        />
        <SkipActions done={false} onBack={onBack} onNext={onNext} />
      </div>
    );
  }

  const { gmail, demo, gmail_ats_senders_only: sendersOnly } = settings.data;
  const connected = gmail.connected && !gmail.expired;

  return (
    <div className="space-y-4 text-sm">
      <p>
        Teky reads {gmailReads(settings.data.alert_emails)} in your Gmail, and sends your alerts
        from your own account.
      </p>
      <p>
        Google’s permission screen will say Teky can read all your mail. Google has no narrower
        choice that still lets Teky search it.{" "}
        {sendersOnly
          ? "Teky only searches mail from job application systems and companies you’ve applied to."
          : "Teky searches your inbox for mail about your applications."}
      </p>
      {connected && gmail.expires_at ? (
        <p>
          Gmail access expires {timeAgo(gmail.expires_at)}. Before then, a banner at the top asks
          you to reconnect.
        </p>
      ) : null}

      {demo ? (
        <p className="bg-muted/50 rounded-lg border px-3 py-2">
          The demo doesn’t connect to Gmail, so there’s nothing to do here.
        </p>
      ) : connected ? (
        <p className="flex items-center gap-2 font-medium">
          <CheckIcon aria-hidden className="size-4 text-emerald-600" />
          Connected
        </p>
      ) : (
        <Button asChild>
          <a href={connectHref(gmail.connect_url)}>
            {gmail.connected ? "Reconnect Gmail" : "Connect Gmail"}
          </a>
        </Button>
      )}

      <SkipActions done={connected} onBack={onBack} onNext={onNext} />
    </div>
  );
}
