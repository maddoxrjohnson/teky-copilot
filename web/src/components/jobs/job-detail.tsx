"use client";

import { ArrowLeftIcon, ExternalLinkIcon } from "lucide-react";
import Link from "next/link";

import { ErrorState } from "@/components/error-state";
import { ExternalLink } from "@/components/external-link";
import { PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import type { ApplicationStatus, JobDetail, RoleApplication } from "@/lib/api/types";
import { formatDate, formatDateTime, humanize } from "@/lib/format";
import { useJob } from "@/lib/queries/jobs";

import { AddDescriptionForm, needsDescription } from "./add-description";
import { CreateApplicationButton } from "./create-application-button";
import { FitScore } from "./fit-score";
import { PlatformBadge, platformLabel } from "./platform-badge";
import { describeLocation, workplaceLabel } from "./workplace";

export function JobDetailView({ id }: { id: string }) {
  const job = useJob(id);

  if (job.isPending) return <JobDetailSkeleton />;

  if (job.isError) {
    const missing =
      job.error instanceof ApiError && (job.error.status === 404 || job.error.status === 422);
    return (
      <>
        <BackLink />
        {missing ? (
          <ErrorState
            title="Job not found."
            error={job.error}
            description="It may have been removed, or the link is wrong."
          />
        ) : (
          <ErrorState title="Couldn’t load this job." error={job.error} onRetry={job.refetch} />
        )}
      </>
    );
  }

  return <JobDetailContent job={job.data} />;
}

const FINISHED: ApplicationStatus[] = ["submitted", "rejected", "withdrawn", "failed"];

function JobDetailContent({ job }: { job: JobDetail }) {
  // Not a job that's unscored, ruled out, or already held by an application: the backend
  // would refuse a description for those.
  const waiting = needsDescription(job);
  const inFlight = job.previous_applications.find(
    (application) => application.job_id === job.id && !FINISHED.includes(application.status),
  );
  const applied = job.previous_applications.filter(
    (application) => application.submitted_at !== null,
  );
  return (
    <>
      <BackLink />
      <PageHeader
        title={job.title}
        description={
          <>
            {job.company.careers_url ? (
              <ExternalLink
                href={job.company.careers_url}
                className="text-foreground font-medium hover:underline"
              >
                {job.company.name}
              </ExternalLink>
            ) : (
              <span className="text-foreground font-medium">{job.company.name}</span>
            )}
            {" · "}
            {describeLocation(job)}
          </>
        }
        actions={
          <>
            <Button variant="outline" asChild>
              <ExternalLink href={job.apply_url}>
                Open posting
                <ExternalLinkIcon aria-hidden />
              </ExternalLink>
            </Button>
            {job.has_description && (
              <CreateApplicationButton
                jobId={job.id}
                inFlightId={inFlight?.id}
                closed={job.closed_at !== null}
              />
            )}
          </>
        }
      />

      <AppliedBefore applications={applied} />

      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_18rem]">
        <section aria-labelledby="job-description" className="min-w-0">
          <h2 id="job-description" className="mb-3 text-sm font-medium">
            Description
          </h2>
          {waiting ? (
            <div className="max-w-prose space-y-3">
              {job.description ? (
                <>
                  <p className="text-muted-foreground text-xs font-medium">Preview</p>
                  <div className="text-sm leading-relaxed whitespace-pre-wrap">
                    {job.description}
                  </div>
                  <p className="text-muted-foreground text-sm">
                    This is only the cut-short preview from the job list, so the job is scored
                    provisionally and Teky won’t apply until it has the full description. Paste it
                    from the listing, or open the listing and use the extension’s “Send this job to
                    Teky”.
                  </p>
                </>
              ) : (
                <p className="text-muted-foreground text-sm">
                  The alert only named this job, so it’s scored from the title and Teky won’t apply
                  until it has a description. Paste it from the listing, or open the listing and use
                  the extension’s “Send this job to Teky”.
                </p>
              )}
              <AddDescriptionForm job={job} />
            </div>
          ) : job.description ? (
            <div className="max-w-prose text-sm leading-relaxed whitespace-pre-wrap">
              {job.description}
            </div>
          ) : (
            <p className="text-muted-foreground text-sm">
              No description was captured for this posting.
            </p>
          )}
        </section>

        <aside aria-label="Job overview" className="space-y-4">
          <Card size="sm">
            <CardHeader>
              <CardTitle>Overview</CardTitle>
            </CardHeader>
            <CardContent>
              <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
                <dt className="text-muted-foreground">Fit</dt>
                <dd>
                  <FitScore score={job.fit_score} provisional={job.fit_provisional} />
                </dd>
                <dt className="text-muted-foreground">Status</dt>
                <dd>
                  {job.closed_at ? (
                    <Badge variant="secondary">Closed {formatDate(job.closed_at)}</Badge>
                  ) : (
                    <Badge variant="outline">Open</Badge>
                  )}
                </dd>
                <dt className="text-muted-foreground">Posted</dt>
                <dd>{job.posted_at ? formatDate(job.posted_at) : "—"}</dd>
                <dt className="text-muted-foreground">Found</dt>
                <dd>{formatDate(job.created_at)}</dd>
                {job.ats_provider && (
                  <>
                    <dt className="text-muted-foreground">ATS</dt>
                    <dd>
                      <PlatformBadge platform={job.ats_provider} />
                    </dd>
                  </>
                )}
                <dt className="text-muted-foreground">Workplace</dt>
                <dd>{workplaceLabel(job.workplace) ?? "Unknown"}</dd>
              </dl>
            </CardContent>
          </Card>

          <Card size="sm">
            <CardHeader>
              <CardTitle>Sources</CardTitle>
            </CardHeader>
            <CardContent>
              {job.sources.length === 0 ? (
                <p className="text-muted-foreground text-sm">No sources recorded.</p>
              ) : (
                <ul className="space-y-3 text-sm">
                  {job.sources.map((source) => (
                    <li
                      key={`${source.source}:${source.external_id}`}
                      className="flex items-center justify-between gap-2"
                    >
                      <div className="min-w-0 space-y-1">
                        <PlatformBadge platform={source.source} />
                        <p className="text-muted-foreground text-xs">
                          Seen {formatDateTime(source.seen_at)}
                        </p>
                      </div>
                      <Button variant="ghost" size="sm" asChild>
                        <ExternalLink href={source.url}>
                          View
                          <span className="sr-only"> on {platformLabel(source.source)}</span>
                          <ExternalLinkIcon aria-hidden />
                        </ExternalLink>
                      </Button>
                    </li>
                  ))}
                </ul>
              )}
            </CardContent>
          </Card>
        </aside>
      </div>
    </>
  );
}

// Applying before is something to know, not a reason to stop: the role may be worth another go.
function AppliedBefore({ applications }: { applications: RoleApplication[] }) {
  const [latest, ...older] = applications;
  if (!latest) return null;
  return (
    <div role="note" className="bg-muted/40 mb-6 space-y-2 rounded-lg border p-3 text-sm">
      <p>
        You applied to this role {appliedOn(latest)}. You can apply again.{" "}
        <Link
          href={`/applications/${latest.id}`}
          className="font-medium underline underline-offset-3"
        >
          View application
        </Link>
      </p>
      {older.length > 0 && (
        <ul className="text-muted-foreground space-y-1">
          {older.map((application) => (
            <li key={application.id}>
              Also{" "}
              <Link href={`/applications/${application.id}`} className="hover:underline">
                {appliedOn(application)}
              </Link>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function appliedOn(application: RoleApplication) {
  const result =
    application.outcome !== "none"
      ? humanize(application.outcome)
      : application.status === "submitted"
        ? "no answer yet"
        : humanize(application.status);
  return `on ${formatDate(application.submitted_at ?? application.created_at)} (${result})`;
}

function BackLink() {
  return (
    <Button variant="ghost" size="sm" className="mb-4 -ml-2" asChild>
      <Link href="/jobs">
        <ArrowLeftIcon aria-hidden />
        All jobs
      </Link>
    </Button>
  );
}

function JobDetailSkeleton() {
  return (
    <div aria-busy className="space-y-4">
      <span className="sr-only">Loading job</span>
      <Skeleton className="h-6 w-24" />
      <Skeleton className="h-7 w-2/3 max-w-md" />
      <Skeleton className="h-4 w-1/3 max-w-xs" />
      <div className="space-y-2 pt-4">
        {Array.from({ length: 6 }, (_, line) => (
          <Skeleton key={line} className="h-4 w-full max-w-prose" />
        ))}
      </div>
    </div>
  );
}
