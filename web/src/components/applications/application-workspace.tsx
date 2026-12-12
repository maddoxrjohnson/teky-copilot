"use client";

import {
  AppWindowIcon,
  ArrowLeftIcon,
  ExternalLinkIcon,
  FileTextIcon,
  FlaskConicalIcon,
  GlobeIcon,
  MailCheckIcon,
  TriangleAlertIcon,
  Undo2Icon,
} from "lucide-react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import type { ReactNode } from "react";

import { ErrorState } from "@/components/error-state";
import { ExternalLink } from "@/components/external-link";
import { PeopleSection } from "@/components/people/people-section";
import { PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { ApiError, apiUrl } from "@/lib/api/client";
import {
  canHandOff,
  canTakeBackFromChrome,
  canWithdraw,
  WITH_A_PERSON,
} from "@/lib/application-actions";
import { formatDate, formatDateTime } from "@/lib/format";
import type { Application } from "@/lib/api/types";
import {
  useApplication,
  useFinishInChrome,
  useHandoffApplication,
  usePreparedForm,
  useTakeBackFromChrome,
} from "@/lib/queries/applications";
import { useEvents } from "@/lib/queries/events";
import { useJob } from "@/lib/queries/jobs";
import { useAppSettings } from "@/lib/queries/settings";

import { ApplicationStatusBadge } from "./application-status-badge";
import { channelLabel } from "./channel";
import { FormPanel } from "./form-panel";
import { JobSummary } from "./job-summary";
import { MakeRealButton } from "./make-real-button";
import { OutcomeSelect } from "./outcome-select";
import { PrepareButton } from "./prepare-button";
import { ResumePanel } from "./resume-panel";
import { ReviewActions } from "./review-actions";
import { WithdrawButton } from "./withdraw-button";
import { StatusTimeline } from "./status-timeline";

/** Finishing in a window opens the prepared form, so with none yet, fill it in first. */
function StuckFormAction({ application }: { application: Application }) {
  // SmartRecruiters turns Teky's browser away, so there's never a form to fill in or open.
  if (application.chrome_only) return <ChromeButton application={application} />;
  return <StuckPreparedFormAction application={application} />;
}

function StuckPreparedFormAction({ application }: { application: Application }) {
  const prepared = usePreparedForm(application.id);
  if (prepared.data === undefined) return null;
  return prepared.data ? (
    <span className="flex flex-wrap items-start justify-end gap-2">
      <ChromeButton application={application} />
      <HandoffButton application={application} />
    </span>
  ) : (
    <PrepareButton application={application} label="Fill in the form" />
  );
}

/** For a site whose CAPTCHA turns Teky's window away: the extension fills it in the user's own
 * Chrome instead. */
function ChromeButton({ application }: { application: Application }) {
  const chrome = useFinishInChrome(application.id);
  const finish = () => {
    const tab = window.open("", "_blank");
    // Cut the posting's link back to Teky's tab, as noopener would.
    if (tab) tab.opener = null;
    chrome.mutate(tab);
  };
  return (
    <Button size="sm" variant="outline" onClick={finish} disabled={chrome.isPending}>
      <GlobeIcon aria-hidden />
      Finish in my Chrome
    </Button>
  );
}

/** When the extension can't finish it either, so "Finish in a window" is offered again. */
function BackToTekyButton({ application }: { application: Application }) {
  const takeBack = useTakeBackFromChrome(application.id);
  return (
    <Button
      size="sm"
      variant="outline"
      onClick={() => takeBack.mutate()}
      disabled={takeBack.isPending}
    >
      <Undo2Icon aria-hidden />
      Back to Teky
    </Button>
  );
}

function HandoffButton({ application }: { application: Application }) {
  const handoff = useHandoffApplication();
  // On a server there's no screen for the window to open on.
  const available = useAppSettings().data?.handoff_available ?? true;
  if (!available) return null;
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
  // The list's filters and page, carried here by its row link. Re-read as a query so the link
  // can only ever lead back to the list.
  const from = new URLSearchParams(useSearchParams().get("from") ?? "").toString();

  return (
    <>
      <Link
        href={from ? `/applications?${from}` : "/applications"}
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

// The extension only matches an approved copilot application, so say what has to happen first.
function chromeOnlyStep(application: Application) {
  if (!application.chrome_only || application.submitted_at !== null) return null;
  const { status, channel } = application;
  if (status === "approved" && channel === "copilot") {
    return "Apply yourself with the copilot. SmartRecruiters blocks Teky’s browser, so open the posting in your Chrome, click the Teky extension to fill it, and submit it yourself.";
  }
  if (status === "needs_human" && channel === "ats") {
    return "Apply yourself with the copilot. SmartRecruiters blocks Teky’s browser, so click Finish in my Chrome first, then open the posting in your Chrome, click the Teky extension to fill it, and submit it yourself.";
  }
  if (["discovered", "matched", "tailored", "pending_review"].includes(status)) {
    return "Apply yourself with the copilot once you approve it. SmartRecruiters blocks Teky’s browser, so after approving, open the posting in your Chrome, click the Teky extension to fill it, and submit it yourself.";
  }
  return null;
}

function Workspace({ application }: { application: Application }) {
  const job = useJob(application.job_id);
  const events = useEvents({ entity_id: application.id, limit: 200 });
  const { title, company_name } = application.job;
  // Sent by the user without Teky, so there's no resume, form or review to show.
  const outside = application.channel === "outside";
  const chromeOnlyNote = chromeOnlyStep(application);
  const outreach = useAppSettings().data?.outreach_enabled ?? true;
  const people = outreach && (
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
                  <ExternalLink
                    href={apiUrl(`/api/resume-versions/${application.resume_version_id}/pdf`)}
                    newTabHint="(opens the PDF in a new tab)"
                  >
                    <FileTextIcon aria-hidden />
                    Resume
                  </ExternalLink>
                </Button>
              )}
              {/* The API refuses to approve a practice run, so it isn't offered. */}
              {!application.practice && (
                <ReviewActions application={application} title={`${title} at ${company_name}`} />
              )}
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

      {application.practice && (
        <div
          role="note"
          className="text-muted-foreground mb-6 flex flex-wrap items-start gap-2 rounded-lg border p-3 text-sm"
        >
          <FlaskConicalIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1">
            This is a practice run: Teky filled in the form to practise and won’t email you about
            it, count it in your stats or submit it.
          </span>
          <MakeRealButton application={application} />
        </div>
      )}

      {application.failure_reason && (
        <div
          role="status"
          className="mb-6 flex flex-wrap items-start gap-2 rounded-lg border border-orange-500/40 bg-orange-500/10 p-3 text-sm text-orange-900 dark:text-orange-200"
        >
          <TriangleAlertIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1">{application.failure_reason}</span>
          {canHandOff(application) && <StuckFormAction application={application} />}
        </div>
      )}

      {chromeOnlyNote && (
        <div
          role="status"
          className="mb-6 flex flex-wrap items-start gap-2 rounded-lg border p-3 text-sm"
        >
          <GlobeIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1">{chromeOnlyNote}</span>
          <Button size="sm" variant="outline" asChild>
            <ExternalLink
              href={application.job.apply_url}
              newTabHint="(opens the posting in a new tab)"
            >
              <ExternalLinkIcon aria-hidden />
              Open the posting
            </ExternalLink>
          </Button>
        </div>
      )}

      {canTakeBackFromChrome(application) && (
        <div
          role="status"
          className="mb-6 flex flex-wrap items-start gap-2 rounded-lg border p-3 text-sm"
        >
          <GlobeIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
          <span className="min-w-0 flex-1">
            Sent to your Chrome for the Teky extension to fill in. Submit it there yourself.
          </span>
          <BackToTekyButton application={application} />
        </div>
      )}

      <div className="grid gap-6 lg:grid-cols-[minmax(0,1fr)_22rem]">
        {outside ? (
          <div className="min-w-0 space-y-6">{people}</div>
        ) : (
          <Tabs
            // A stuck application is usually stuck on the form, so that's where to start.
            defaultValue={WITH_A_PERSON.includes(application.status) ? "form" : "resume"}
            className="min-w-0 gap-4"
          >
            <TabsList aria-label="Application sections">
              <TabsTrigger value="resume">Resume</TabsTrigger>
              <TabsTrigger value="form">Form</TabsTrigger>
            </TabsList>
            <TabsContent value="resume" className="space-y-6">
              <Section title="Resume">
                <ResumePanel application={application} events={events.data?.items ?? []} />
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
