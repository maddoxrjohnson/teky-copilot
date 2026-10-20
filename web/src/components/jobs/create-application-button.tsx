"use client";

import { CheckIcon, SendIcon } from "lucide-react";
import Link from "next/link";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { ApiError } from "@/lib/api/client";
import { humanize } from "@/lib/format";
import { useCreateApplication } from "@/lib/queries/applications";

export function CreateApplicationButton({ jobId }: { jobId: string }) {
  const create = useCreateApplication();
  const alreadyExists = create.error instanceof ApiError && create.error.status === 409;

  if (create.isSuccess || alreadyExists) {
    return (
      <p role="status" className="flex items-center gap-2 text-sm">
        <CheckIcon aria-hidden className="size-4 text-emerald-600 dark:text-emerald-400" />
        {create.isSuccess
          ? `Application created (${humanize(create.data.status)}).`
          : "Already has an application."}
        <Link
          href={create.isSuccess ? `/applications/${create.data.id}` : "/applications"}
          className="font-medium underline underline-offset-3"
        >
          {create.isSuccess ? "View application" : "View applications"}
        </Link>
      </p>
    );
  }

  return (
    <Button
      disabled={create.isPending}
      onClick={() =>
        create.mutate(
          { job_id: jobId, channel: "ats" },
          {
            onSuccess: () => toast.success("Application created"),
            onError: (error) => {
              if (error instanceof ApiError && error.status === 409) return;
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
