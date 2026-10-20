"use client";

import { ExternalLinkIcon, FileTextIcon } from "lucide-react";
import Link from "next/link";
import { useState } from "react";

import { ErrorState } from "@/components/error-state";
import { PlatformBadge } from "@/components/jobs/platform-badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { CopilotQueued } from "@/lib/api/types";
import { timeAgo } from "@/lib/format";
import { apiUrl } from "@/lib/api/client";
import { useCopilotWaiting, useMarkSubmitted } from "@/lib/queries/copilot";

/** Approved applications on boards Teky never visits, waiting for the user and the extension. */
export function CopilotQueue() {
  const waiting = useCopilotWaiting();

  if (waiting.isError) {
    return (
      <ErrorState
        title="Couldn’t load the copilot queue."
        error={waiting.error}
        onRetry={waiting.refetch}
      />
    );
  }
  if (!waiting.data?.length) return null;

  return (
    <section aria-labelledby="copilot-queue" className="space-y-2">
      <div>
        <h2 id="copilot-queue" className="font-medium">
          Copilot queue
        </h2>
        <p className="text-muted-foreground text-sm">
          Approved, and waiting for you. Open the listing, start the application, and use the Teky
          extension to fill it in. You review and submit it yourself.
        </p>
      </div>
      <ul className="divide-y rounded-lg border">
        {waiting.data.map((item) => (
          <QueuedRow key={item.application_id} item={item} />
        ))}
      </ul>
    </section>
  );
}

function QueuedRow({ item }: { item: CopilotQueued }) {
  const submit = useMarkSubmitted();
  const [confirming, setConfirming] = useState(false);
  const { job } = item;
  const name = `${job.title} at ${job.company}`;

  return (
    <li aria-label={name} className="flex flex-wrap items-center justify-between gap-3 px-3 py-2">
      <div className="min-w-0">
        <Link
          href={`/applications/${item.application_id}`}
          className="block truncate font-medium hover:underline"
        >
          {job.title}
        </Link>
        <p className="text-muted-foreground flex flex-wrap items-center gap-x-2 text-xs">
          <span>{job.company}</span>
          {job.platform && <PlatformBadge platform={job.platform} />}
          <span>
            approved <time dateTime={item.approved_at}>{timeAgo(item.approved_at)}</time>
          </span>
        </p>
      </div>
      <div className="flex flex-wrap gap-2">
        <Button asChild size="sm" variant="outline">
          <a href={job.url} target="_blank" rel="noreferrer">
            <ExternalLinkIcon aria-hidden />
            Open listing
            <span className="sr-only"> (opens in a new tab)</span>
          </a>
        </Button>
        {item.resume_pdf_url && (
          <Button asChild size="sm" variant="outline">
            <a href={apiUrl(item.resume_pdf_url)} target="_blank" rel="noreferrer">
              <FileTextIcon aria-hidden />
              Resume PDF
            </a>
          </Button>
        )}
        <Button size="sm" disabled={submit.isPending} onClick={() => setConfirming(true)}>
          Mark submitted
        </Button>
      </div>

      <Dialog open={confirming} onOpenChange={setConfirming}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Did you submit it?</DialogTitle>
            <DialogDescription>
              Only mark {name} as submitted once you’ve pressed Submit on the site yourself.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirming(false)}>
              Not yet
            </Button>
            <Button
              autoFocus
              onClick={() => {
                setConfirming(false);
                submit.mutate(item.application_id);
              }}
            >
              I submitted it
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </li>
  );
}
