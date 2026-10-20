"use client";

import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import type { ReviewItem } from "@/lib/api/types";
import { useApplication } from "@/lib/queries/applications";
import { useJob } from "@/lib/queries/jobs";
import { useOutreachDrafts } from "@/lib/queries/outreach-drafts";

const PENDING_DRAFTS = { status: "pending_review", limit: 200 } as const;

/** The thing under review: a job application or an outreach draft. */
export function ReviewSubject({ item }: { item: ReviewItem }) {
  return item.kind === "outreach" ? (
    <DraftSummary draftId={item.subject_id} />
  ) : (
    <ApplicationSummary applicationId={item.subject_id} />
  );
}

function ApplicationSummary({ applicationId }: { applicationId: string }) {
  const application = useApplication(applicationId);
  if (application.isPending) return <SummarySkeleton />;
  if (application.isError) return <Unavailable what="application" />;
  return <JobSummaryLine jobId={application.data.job_id} channel={application.data.channel} />;
}

function JobSummaryLine({ jobId, channel }: { jobId: string; channel: string }) {
  const { data: job, isPending, isError } = useJob(jobId);
  if (isPending) return <SummarySkeleton />;
  if (isError) return <Unavailable what="job" />;

  return (
    <div className="min-w-0 space-y-1">
      <p className="truncate font-medium">{job.title}</p>
      <p className="text-muted-foreground flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
        <span>{job.company.name}</span>
        {job.location && <span>· {job.location}</span>}
        <Badge variant="outline" className="uppercase">
          {channel}
        </Badge>
        {job.fit_score !== null && (
          <Badge variant="outline">fit {Math.round(job.fit_score * 100)}%</Badge>
        )}
      </p>
    </div>
  );
}

function DraftSummary({ draftId }: { draftId: string }) {
  const { data, isPending, isError } = useOutreachDrafts(PENDING_DRAFTS);
  if (isPending) return <SummarySkeleton />;
  const draft = data?.items.find((d) => d.id === draftId);
  if (isError || !draft) return <Unavailable what="draft" />;

  return (
    <div className="min-w-0 space-y-1">
      <p className="truncate font-medium">{draft.subject || "(no subject)"}</p>
      <p className="text-muted-foreground line-clamp-2 text-xs whitespace-pre-line">{draft.body}</p>
      <Badge variant="outline" className="capitalize">
        {draft.channel}
      </Badge>
    </div>
  );
}

function SummarySkeleton() {
  return (
    <div className="space-y-2" aria-hidden>
      <Skeleton className="h-4 w-56" />
      <Skeleton className="h-3 w-32" />
    </div>
  );
}

function Unavailable({ what }: { what: string }) {
  return <p className="text-muted-foreground text-sm">Couldn’t load this {what}.</p>;
}
