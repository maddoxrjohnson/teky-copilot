"use client";

import { CheckIcon, SendIcon } from "lucide-react";
import Link from "next/link";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { humanize } from "@/lib/format";
import { applicationConflict, useCreateApplication } from "@/lib/queries/applications";

/** `inFlightId`: an application for this job still on its way, which stops a second one. */
export function CreateApplicationButton({
  jobId,
  inFlightId,
  closed = false,
}: {
  jobId: string;
  inFlightId?: string;
  closed?: boolean;
}) {
  const create = useCreateApplication();
  const conflict = applicationConflict(create.error);

  if (inFlightId && !create.isSuccess) {
    return (
      <p role="status" className="flex items-center gap-2 text-sm">
        An application for this job is on its way.
        <Link
          href={`/applications/${inFlightId}`}
          className="font-medium underline underline-offset-3"
        >
          View application
        </Link>
      </p>
    );
  }

  if (closed && !create.isSuccess) {
    return (
      <p role="status" className="text-muted-foreground text-sm">
        This posting has closed.
      </p>
    );
  }

  if (create.isSuccess || conflict) {
    const href = create.isSuccess
      ? `/applications/${create.data.id}`
      : conflict?.existingId
        ? `/applications/${conflict.existingId}`
        : "/applications";
    return (
      <p role="status" className="flex items-center gap-2 text-sm">
        <CheckIcon aria-hidden className="size-4 text-emerald-600 dark:text-emerald-400" />
        {create.isSuccess
          ? create.data.channel === "copilot"
            ? "Application created for the copilot. You fill it in and submit it yourself."
            : `Application created (${humanize(create.data.status)}).`
          : "Already has an application."}
        <Link href={href} className="font-medium underline underline-offset-3">
          {create.isSuccess || conflict?.existingId ? "View application" : "View applications"}
        </Link>
      </p>
    );
  }

  return (
    <Button
      disabled={create.isPending}
      onClick={() =>
        create.mutate(
          { job_id: jobId },
          {
            onSuccess: () => toast.success("Application created"),
            onError: (error) => {
              if (applicationConflict(error)) return;
              toast.error("Could not create application", { description: error.message });
            },
          },
        )
      }
    >
      <SendIcon aria-hidden />
      {create.isPending ? "Creating…" : "Create application"}
    </Button>
  );
}
