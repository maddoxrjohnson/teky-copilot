"use client";

import {
  AppWindowIcon,
  ArrowLeftIcon,
  FileTextIcon,
  MailCheckIcon,
  TriangleAlertIcon,
} from "lucide-react";
import Link from "next/link";
import type { ReactNode } from "react";

import { ErrorState } from "@/components/error-state";
import { PeopleSection } from "@/components/people/people-section";
import { PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ApiError, apiUrl } from "@/lib/api/client";
import { formatDate, formatDateTime } from "@/lib/format";
import type { Application } from "@/lib/api/types";
import { useApplication, useHandoffApplication, usePreparedForm } from "@/lib/queries/applications";
import { useEvents } from "@/lib/queries/events";
import { useJob } from "@/lib/queries/jobs";

import { ApplicationStatusBadge } from "./application-status-badge";
import { channelLabel } from "./channel";
import { FormPanel, PrepareButton } from "./form-panel";
import { JobSummary } from "./job-summary";
import { OutcomeSelect } from "./outcome-select";
import { ResumePanel } from "./resume-panel";
import { ReviewActions } from "./review-actions";
import { WithdrawButton, canWithdraw } from "./withdraw-button";
import { StatusTimeline } from "./status-timeline";

// A stuck ATS form the user can finish by hand, say past a CAPTCHA Teky won't solve.
function isStuckForm(application: Application) {
  return (
    application.channel === "ats" &&
    application.status === "needs_human" &&
    application.submitted_at === null
  );
}

/** Finishing in a window opens the prepared form, so with none yet, fill it in first. */
function StuckFormAction({ application }: { application: Application }) {
  const prepared = usePreparedForm(application.id);
  if (prepared.data === undefined) return null;
  return prepared.data ? (
    <HandoffButton application={application} />
  ) : (
    <PrepareButton application={application} label="Fill in the form" />
  );
}

function HandoffButton({ application }: { application: Application }) {
  const handoff = useHandoffApplication();
  return (
    <span className="flex flex-col items-end gap-1">
      <Button
        size="sm"
        variant="outline"
        onClick={() => handoff.mutate(application.id)}
        disabled={handoff.isPending}
      >
        <AppWindowIcon aria-hidden />
        Finish in a window
      </Button>
      {application.handed_off_at && (
        <span className="text-xs">
          Opened {formatDateTime(application.handed_off_at)}. Teky marks it submitted once it sees
          the confirmation page or email.
        </span>
      )}
    </span>
  );
}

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
  const { title, company_name } = application.job;
  // Sent by the user without Teky, so there's no resume, form or review to show.
  const outside = application.channel === "outside";
  const people = (
    <Section title="People">
      <PeopleSection companyId={application.job.company_id} applicationId={application.id} />
    </Section>
  );

  return (
    <>
      <PageHeader
        title={title}
        description={
          <span className="flex flex-wrap items-center gap-2">
            {company_name}
            <ApplicationStatusBadge status={application.status} />
            {outside && <Badge variant="outline">{channelLabel(application.channel)}</Badge>}
          </span>
        }
        actions={
          !outside && (
            <>
              {application.resume_version_id && (
                <Button variant="outline" size="sm" asChild>
                  <a
                    href={apiUrl(`/api/resume-versions/${application.resume_version_id}/pdf`)}
                    target="_blank"
                    rel="noreferrer"
                  >
                    <FileTextIcon aria-hidden />
                    Resume
                    <span className="sr-only">(opens the PDF in a new tab)</span>
                  </a>
                </Button>
              )}
              <ReviewActions application={application} title={`${title} at ${company_name}`} />
            </>
          )
        }
      />

      {outside && (
        <p
          role="note"
          className="text-muted-foreground mb-6 flex items-start gap-2 rounded-lg border p-3 text-sm"
        >
          <MailCheckIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span>
            You applied to this one yourself. Teky recorded it from the confirmation email
            {application.submitted_at && ` of ${formatDate(application.submitted_at)}`}, so it
            counts in your stats and Teky won’t apply to the role again too soon.
          </span>
        </p>
      )}

      {application.failure_reason && (
        <div
          role="status"
          className="mb-6 flex flex-wrap items-start gap-2 rounded-lg border border-orange-500/40 bg-orange-500/10 p-3 text-sm text-orange-900 dark:text-orange-200"
        >
          <TriangleAlertIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1">{application.failure_reason}</span>
          {isStuckForm(application) && <StuckFormAction application={application} />}
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
        {outside ? (
          <div className="min-w-0 space-y-6">{people}</div>
        ) : (
          <Tabs
            // A stuck application is usually stuck on the form, so that's where to start.
            defaultValue={application.status === "needs_human" ? "form" : "resume"}
            className="min-w-0 gap-4"
          >
            <TabsList aria-label="Application sections">
              <TabsTrigger value="resume">Resume</TabsTrigger>
              <TabsTrigger value="form">Form</TabsTrigger>
            </TabsList>
            <TabsContent value="resume" className="space-y-6">
              <Section title="Tailored resume">
                <ResumePanel
                  versionId={application.resume_version_id}
                  events={events.data?.items ?? []}
                />
              </Section>
            </TabsContent>
            <TabsContent value="form">
              <Section title="Application form">
                <FormPanel application={application} />
              </Section>
            </TabsContent>
            {people}
          </Tabs>
        )}
        <div className="min-w-0 space-y-6">
          {application.status === "submitted" && (
            <Section title="Response">
              <OutcomeSelect application={application} />
            </Section>
          )}
          {canWithdraw(application) && <WithdrawButton application={application} />}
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
