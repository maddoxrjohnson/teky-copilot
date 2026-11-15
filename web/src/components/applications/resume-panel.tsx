"use client";

import { ExternalLinkIcon } from "lucide-react";
import Link from "next/link";

import { ExternalLink } from "@/components/external-link";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { apiUrl } from "@/lib/api/client";
import { cn } from "@/lib/utils";
import type { Application, Event } from "@/lib/api/types";
import { canTailor } from "@/lib/application-actions";
import { useSetResumeMode } from "@/lib/queries/applications";
import { useMasterResume, useResumeImport, useResumeVersion } from "@/lib/queries/resume";
import { usePreferences } from "@/lib/queries/settings";
import { diffResume, unreadableFacts } from "@/lib/resume-diff";

import { ResumeDiff } from "./resume-diff";

export function ResumePanel({
  application,
  events,
}: {
  application: Application;
  events: Event[];
}) {
  const versionId = application.resume_version_id;
  const version = useResumeVersion(versionId);
  const master = useMasterResume();
  const setMode = useSetResumeMode();
  const preferences = usePreferences();

  if (!versionId) {
    // Null follows the preferences; unreadable ones mean tailored, as in the worker.
    const mode =
      application.resume_mode ??
      preferences.data?.resume_mode ??
      (preferences.isError ? "tailored" : undefined);
    if (mode === undefined) {
      return <Skeleton className="h-4 w-1/2" aria-label="Loading resume" />;
    }
    // Shown only while the app is still waiting on one, which is when the reason is current.
    const waiting = canTailor(application)
      ? events.findLast((event) => event.kind === "tailoring_skipped")
      : undefined;
    const reason = typeof waiting?.payload.reason === "string" ? waiting.payload.reason : null;
    return (
      <div className="space-y-3">
        <p className="text-muted-foreground text-sm first-letter:uppercase">
          {reason
            ? `${reason}.`
            : mode === "as_is"
              ? "Your resume isn't attached yet."
              : "No tailored resume yet. Re-tailor to generate one."}
        </p>
        {canTailor(application) && mode !== "as_is" && <UseAsIs application={application} />}
      </div>
    );
  }

  const pdfUrl = apiUrl(`/api/resume-versions/${versionId}/pdf`);
  const original = version.data?.original === true;
  const switchable = version.data !== undefined && canTailor(application);
  const noMaster = master.isError ? "Teky has no master resume to tailor from yet." : null;
  const pdf = (
    <iframe
      src={pdfUrl}
      title={original ? "Your resume PDF" : "Tailored resume PDF"}
      className="h-[75vh] w-full rounded-md border bg-white"
    />
  );

  if (original) {
    return (
      <div className="space-y-4">
        <div className="flex flex-wrap items-center gap-2">
          <Badge
            variant="secondary"
            className="bg-emerald-500/15 text-emerald-800 dark:text-emerald-300"
          >
            Your resume, unchanged
          </Badge>
          {switchable && (
            <Button
              variant="outline"
              size="sm"
              className="ml-auto"
              disabled={noMaster !== null || setMode.isPending}
              aria-describedby={noMaster ? "no-master-reason" : undefined}
              onClick={() => setMode.mutate({ id: application.id, mode: "tailored" })}
            >
              Switch to tailored
            </Button>
          )}
          <Button variant="ghost" size="sm" className={switchable ? undefined : "ml-auto"} asChild>
            <ExternalLink href={pdfUrl}>
              <ExternalLinkIcon aria-hidden />
              Open PDF
            </ExternalLink>
          </Button>
        </div>
        {switchable && noMaster && (
          <p id="no-master-reason" className="text-muted-foreground text-xs">
            {noMaster}
          </p>
        )}
        {pdf}
      </div>
    );
  }

  return (
    <Tabs defaultValue="pdf">
      <div className="flex flex-wrap items-center gap-2">
        <TabsList>
          <TabsTrigger value="pdf">PDF</TabsTrigger>
          <TabsTrigger value="changes">Changes</TabsTrigger>
        </TabsList>
        {version.data && (
          <Badge
            variant="secondary"
            className={
              version.data.verified
                ? "bg-emerald-500/15 text-emerald-800 dark:text-emerald-300"
                : "bg-amber-500/15 text-amber-800 dark:text-amber-300"
            }
          >
            {version.data.verified ? "Verified readable" : "Not verified"}
          </Badge>
        )}
        {switchable && <UseAsIs application={application} className="ml-auto" />}
        <Button variant="ghost" size="sm" className={switchable ? undefined : "ml-auto"} asChild>
          <Link href={`/resume?version=${versionId}`}>View on master resume</Link>
        </Button>
        <Button variant="ghost" size="sm" asChild>
          <ExternalLink href={pdfUrl}>
            <ExternalLinkIcon aria-hidden />
            Open PDF
          </ExternalLink>
        </Button>
      </div>

      <TabsContent value="changes" className="pt-4">
        {version.isPending || master.isPending ? (
          <div className="space-y-2" aria-busy="true" aria-label="Loading resume changes">
            <Skeleton className="h-4 w-1/3" />
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : version.isError || master.isError ? (
          <p role="alert" className="text-destructive text-sm">
            Couldn’t load the resume: {(version.error ?? master.error)?.message}
          </p>
        ) : version.data.tailored === null ? (
          <p className="bg-muted/60 text-muted-foreground rounded-md px-3 py-2 text-xs">
            This version was tailored before Teky kept a record of each bullet, so there is no diff.
            Check the PDF, or see which facts it used on the master resume.
          </p>
        ) : (
          <ResumeDiff
            diff={diffResume(
              master.data,
              version.data.tailored,
              unreadableFacts(events, versionId),
            )}
          />
        )}
      </TabsContent>

      <TabsContent value="pdf" className="pt-4">
        {pdf}
      </TabsContent>
    </Tabs>
  );
}

function UseAsIs({ application, className }: { application: Application; className?: string }) {
  const upload = useResumeImport();
  const setMode = useSetResumeMode();
  const id = `no-upload-${application.id}`;
  const missing = upload.data?.status === "none";

  return (
    <div className={cn("flex flex-wrap items-center gap-2", className)}>
      <Button
        variant="outline"
        size="sm"
        disabled={missing || setMode.isPending}
        aria-describedby={missing ? id : undefined}
        onClick={() => setMode.mutate({ id: application.id, mode: "as_is" })}
      >
        Use my resume as it is
      </Button>
      {missing && (
        <span id={id} className="text-muted-foreground text-xs">
          Upload your resume in Settings first.
        </span>
      )}
    </div>
  );
}
