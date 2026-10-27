"use client";

import { MailIcon } from "lucide-react";
import Link from "next/link";

import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import type { ApplicationDetail, InterviewStage } from "@/lib/api/types";
import { formatDate, humanize, plural } from "@/lib/format";

/** What a number on the analytics page is made of. */
export interface Breakdown {
  title: string;
  applications: ApplicationDetail[];
  /** List the interview stages by kind instead of the applications. */
  byInterview?: boolean;
}

export const INTERVIEW_KINDS: Record<string, string> = {
  online_assessment: "Online assessment",
  phone_screen: "Phone screen",
  technical: "Technical interview",
  behavioral: "Behavioral interview",
  onsite: "Onsite / final round",
  other: "Other interview",
  unspecified: "Stage not recorded",
};

export function gmailLink(gmailId: string) {
  return `https://mail.google.com/mail/u/0/#all/${gmailId}`;
}

export function BreakdownSheet({
  breakdown,
  onOpenChange,
}: {
  breakdown: Breakdown | null;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Sheet open={breakdown !== null} onOpenChange={onOpenChange}>
      {breakdown && (
        <SheetContent className="overflow-y-auto">
          <SheetHeader>
            <SheetTitle>{breakdown.title}</SheetTitle>
            <SheetDescription>
              {plural(breakdown.applications.length, "application")}
            </SheetDescription>
          </SheetHeader>
          <div className="px-4 pb-6">
            {breakdown.applications.length === 0 ? (
              <p className="text-muted-foreground text-sm">None in this range.</p>
            ) : breakdown.byInterview ? (
              <InterviewGroups applications={breakdown.applications} />
            ) : (
              <ul className="divide-y">
                {breakdown.applications.map((app) => (
                  <li key={app.id} className="py-2.5">
                    <ApplicationLine app={app} />
                    {app.outcome !== "none" && (
                      <p className="text-muted-foreground mt-0.5 text-xs">
                        {humanize(app.outcome)}
                        {app.outcome_at && ` · ${formatDate(app.outcome_at)}`}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </SheetContent>
      )}
    </Sheet>
  );
}

function ApplicationLine({ app }: { app: ApplicationDetail }) {
  return (
    <div>
      <Link href={`/applications/${app.id}`} className="font-medium hover:underline">
        {app.title}
      </Link>
      <p className="text-muted-foreground text-xs">
        {app.company}
        {app.submitted_at && ` · submitted ${formatDate(app.submitted_at)}`}
      </p>
    </div>
  );
}

function InterviewGroups({ applications }: { applications: ApplicationDetail[] }) {
  const groups = new Map<string, { app: ApplicationDetail; stage: InterviewStage }[]>();
  for (const app of applications) {
    for (const stage of app.interviews) {
      groups.set(stage.kind, [...(groups.get(stage.kind) ?? []), { app, stage }]);
    }
  }
  const order = Object.keys(INTERVIEW_KINDS);
  const kinds = [...groups.keys()].sort((a, b) => order.indexOf(a) - order.indexOf(b));
  return (
    <div className="space-y-5">
      {kinds.map((kind) => (
        <section key={kind} aria-label={INTERVIEW_KINDS[kind] ?? humanize(kind)}>
          <h3 className="mb-1 text-sm font-semibold">
            {INTERVIEW_KINDS[kind] ?? humanize(kind)}{" "}
            <span className="text-muted-foreground font-normal">{groups.get(kind)?.length}</span>
          </h3>
          <ul className="divide-y">
            {groups.get(kind)?.map(({ app, stage }, i) => (
              <li key={`${app.id}-${i}`} className="flex items-start justify-between gap-3 py-2.5">
                <div className="min-w-0">
                  <ApplicationLine app={app} />
                  {stage.at && (
                    <p className="text-muted-foreground text-xs">{formatDate(stage.at)}</p>
                  )}
                </div>
                {stage.gmail_id && (
                  <a
                    href={gmailLink(stage.gmail_id)}
                    target="_blank"
                    rel="noreferrer"
                    className="text-primary inline-flex shrink-0 items-center gap-1 text-xs hover:underline"
                    title={stage.subject ?? undefined}
                  >
                    <MailIcon className="size-3.5" aria-hidden />
                    Open email
                  </a>
                )}
              </li>
            ))}
          </ul>
        </section>
      ))}
    </div>
  );
}
