"use client";

import { ExternalLinkIcon } from "lucide-react";
import Link from "next/link";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { API_URL } from "@/lib/api/client";
import type { Event } from "@/lib/api/types";
import { useMasterResume, useResumeVersion } from "@/lib/queries/resume";
import { diffResume, unreadableFacts } from "@/lib/resume-diff";

import { ResumeDiff } from "./resume-diff";

export function ResumePanel({ versionId, events }: { versionId: string | null; events: Event[] }) {
  const version = useResumeVersion(versionId);
  const master = useMasterResume();

  if (!versionId) {
    return (
      <p className="text-muted-foreground text-sm">
        No tailored resume yet. Re-tailor to generate one.
      </p>
    );
  }

  const pdfUrl = `${API_URL}/api/resume-versions/${versionId}/pdf`;

  return (
    <Tabs defaultValue="changes">
      <div className="flex flex-wrap items-center gap-2">
        <TabsList>
          <TabsTrigger value="changes">Changes</TabsTrigger>
          <TabsTrigger value="pdf">PDF</TabsTrigger>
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
        <Button variant="ghost" size="sm" className="ml-auto" asChild>
          <Link href={`/resume?version=${versionId}`}>View on master resume</Link>
        </Button>
        <Button variant="ghost" size="sm" asChild>
          <a href={pdfUrl} target="_blank" rel="noreferrer">
            <ExternalLinkIcon aria-hidden />
            Open PDF
            <span className="sr-only">(opens in a new tab)</span>
          </a>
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
        <iframe
          src={pdfUrl}
          title="Tailored resume PDF"
          className="h-[75vh] w-full rounded-md border bg-white"
        />
      </TabsContent>
    </Tabs>
  );
}
