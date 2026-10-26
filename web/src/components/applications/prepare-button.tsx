"use client";

import { FileTextIcon } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { Application } from "@/lib/api/types";
import { isWorking, useQueuedWork, usePrepareApplication } from "@/lib/queries/applications";

export function PrepareButton({ application, label }: { application: Application; label: string }) {
  const prepare = usePrepareApplication();
  const work = useQueuedWork(application.id);
  // Until the worker is done the page polls, so this flips back by itself.
  const filling = work?.kind === "prepare" && isWorking(application, work);
  return (
    <Button
      variant="outline"
      size="sm"
      disabled={prepare.isPending || filling}
      onClick={() => prepare.mutate(application.id)}
    >
      <FileTextIcon aria-hidden />
      {prepare.isPending ? "Queuing…" : filling ? "Filling in the form…" : label}
    </Button>
  );
}
