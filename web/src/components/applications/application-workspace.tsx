"use client";

import { ArrowLeftIcon, TriangleAlertIcon } from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";

import { ErrorState } from "@/components/error-state";
import { PageHeader } from "@/components/page-header";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import type { Application } from "@/lib/api/types";
import { useApplication } from "@/lib/queries/applications";
import { useEvents } from "@/lib/queries/events";
import { useJob } from "@/lib/queries/jobs";

import { AnswersTable } from "./answers-table";
import { ApplicationStatusBadge } from "./application-status-badge";
import { JobSummary } from "./job-summary";
import { ResumePanel } from "./resume-panel";
import { ReviewActions } from "./review-actions";
import { StatusTimeline } from "./status-timeline";

export function ApplicationWorkspace({ id }: { id: string }) {
  const application = useApplication(id);

  return (
    <>
      <Link
        href="/applications"
        className="text-muted-foreground hover:text-foreground focus-visible:ring-ring/50 mb-4 inline-flex items-center gap-1 rounded-sm text-sm focus-visible:ring-3 focus-visible:outline-none"
      >
        <ArrowLeftIcon className="size-4" aria-hidden />
        Applications
      </Link>
      {application.isPending ? (
        <WorkspaceSkeleton />
      ) : application.isError ? (
        application.error instanceof ApiError && application.error.status === 404 ? (
          <ErrorState title="This application doesn’t exist." error={application.error} />
        ) : (
          <ErrorState
            title="Couldn’t load this application."
            error={application.error}
            onRetry={application.refetch}
          />
        )
      ) : (
        <Workspace application={application.data} />
      )}
    </>
  );
}

function Workspace({ application }: { application: Application }) {
  const job = useJob(application.job_id);
  const events = useEvents({ entity_id: application.id, limit: 200 });
  const title = job.data ? `${job.data.title} at ${job.data.company.name}` : "this application";

  return (
    <>
      <PageHeader
        title={job.data?.title ?? "Application"}
        description={
          <span className="flex flex-wrap items-center gap-2">
            {job.data?.company.name}
            <ApplicationStatusBadge status={application.status} />
          </span>
        }
        actions={<ReviewActions application={application} title={title} />}
      />

      {application.failure_reason && (
        <p
          role="status"
          className="mb-6 flex items-start gap-2 rounded-lg border border-orange-500/40 bg-orange-500/10 p-3 text-sm text-orange-900 dark:text-orange-200"
        >
          <TriangleAlertIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
          {application.failure_reason}
        </p>
      )}

      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
        <div className="min-w-0 space-y-6">
          <Section title="Tailored resume">
            <ResumePanel
              versionId={application.resume_version_id}
              events={events.data?.items ?? []}
            />
          </Section>
          <Section title="Form answers">
            <AnswersTable answers={application.answers} />
          </Section>
        </div>
        <div className="min-w-0 space-y-6">
          <Section title="Job">
            {job.isPending ? (
              <Skeleton className="h-32 w-full" />
            ) : job.isError ? (
              <p className="text-muted-foreground text-sm">Couldn’t load the job.</p>
            ) : (
              <JobSummary job={job.data} />
            )}
          </Section>
          <Section title="Timeline">
            {events.isPending ? (
              <Skeleton className="h-32 w-full" />
            ) : events.isError ? (
              <p className="text-muted-foreground text-sm">Couldn’t load activity.</p>
            ) : (
              <StatusTimeline events={events.data.items} />
            )}
          </Section>
        </div>
      </div>
    </>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>{title}</h2>
        </CardTitle>
      </CardHeader>
      <CardContent>{children}</CardContent>
    </Card>
  );
}

function WorkspaceSkeleton() {
  return (
    <div className="space-y-6" aria-busy="true" aria-label="Loading application">
      <Skeleton className="h-8 w-72" />
      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
        <Skeleton className="h-96 w-full" />
        <Skeleton className="h-64 w-full" />
      </div>
    </div>
  );
}
