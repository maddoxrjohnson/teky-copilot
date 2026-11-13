"use client";

import { ChartNoAxesColumnIcon } from "lucide-react";
import { useState, type ReactNode } from "react";

import { ErrorState } from "@/components/error-state";
import { isPlatform, platformLabel } from "@/components/jobs/platform-badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import type { Analytics, ApplicationDetail } from "@/lib/api/types";
import { useAnalytics } from "@/lib/queries/analytics";

import { BreakdownSheet, type Breakdown } from "./breakdown-sheet";
import {
  FunnelChart,
  RateBars,
  ResponseTimeChart,
  WeeklyChart,
  percent,
  stageLabel,
} from "./charts";
import { plural } from "@/lib/format";

const RANGES = [
  { days: "30", label: "Last 30 days" },
  { days: "90", label: "Last 90 days" },
  { days: "365", label: "Last year" },
];

function startFor(days: number, today = new Date()) {
  const start = new Date(today);
  start.setUTCDate(start.getUTCDate() - (days - 1));
  return start.toISOString().slice(0, 10);
}

export function AnalyticsView() {
  const [days, setDays] = useState("90");
  const analytics = useAnalytics({ start: startFor(Number(days)) });

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-2">
        <Label htmlFor="analytics-range" className="text-muted-foreground">
          Range
        </Label>
        <Select value={days} onValueChange={setDays}>
          <SelectTrigger id="analytics-range" className="min-w-36">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {RANGES.map((range) => (
              <SelectItem key={range.days} value={range.days}>
                {range.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      {analytics.isPending ? (
        <AnalyticsSkeleton />
      ) : analytics.isError ? (
        <ErrorState
          title="Couldn’t load analytics."
          error={analytics.error}
          onRetry={analytics.refetch}
        />
      ) : isEmpty(analytics.data) ? (
        <EmptyState />
      ) : (
        <Report data={analytics.data} />
      )}
    </div>
  );
}

const RESUMES: Record<string, string> = {
  tailored: "Tailored resume",
  master: "Master resume",
  as_is: "Your resume, unchanged",
  outside: "Applied yourself",
};

function platformName(key: string) {
  return isPlatform(key) ? platformLabel(key) : "Unknown";
}

function isEmpty({ kpis }: Analytics) {
  return !kpis.jobs_discovered && !kpis.applications && !kpis.outreach_sent;
}

function Report({ data }: { data: Analytics }) {
  const { kpis, time_to_response: timing } = data;
  const [breakdown, setBreakdown] = useState<Breakdown | null>(null);
  const reached = (stage: string) => data.applications.filter((a) => a.stages.includes(stage));
  const submitted = reached("submitted");
  const show = (title: string, applications: ApplicationDetail[], byInterview = false) =>
    setBreakdown({ title, applications, byInterview });
  return (
    <>
      <BreakdownSheet breakdown={breakdown} onOpenChange={(open) => !open && setBreakdown(null)} />
      <dl className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        <Kpi
          label="Submitted"
          value={kpis.submitted}
          detail={`of ${kpis.applications} applications`}
          onSelect={() => show("Submitted", submitted)}
        />
        <Kpi
          label="Response rate"
          value={percent(kpis.response_rate)}
          detail={`${kpis.responses} heard back`}
          onSelect={() => show("Heard back", reached("response"))}
        />
        <Kpi
          label="Interviews"
          value={kpis.interviews}
          detail={plural(kpis.offers, "offer")}
          onSelect={() =>
            show(
              "Interviews",
              data.applications.filter((a) => a.outcome === "interview"),
              true,
            )
          }
        />
        <Kpi
          label="Outreach replies"
          value={percent(kpis.outreach_reply_rate)}
          detail={`${kpis.outreach_replied} of ${kpis.outreach_sent} sent`}
        />
        <Kpi
          label="Median time to hear back"
          value={
            timing.application_median_days == null ? "–" : `${timing.application_median_days}d`
          }
          detail="after submitting"
        />
      </dl>

      <div className="grid gap-6 lg:grid-cols-2">
        <Section title="Funnel">
          <FunnelChart
            funnel={data.funnel}
            onSelect={(stage) => show(stageLabel(stage), reached(stage))}
          />
        </Section>
        <Section title="Weekly activity">
          <WeeklyChart weeks={data.weekly} />
        </Section>
        <Section title="Response rate by platform">
          <RateBars
            rows={data.by_platform}
            label="By platform"
            empty="Nothing submitted in this range."
            name={platformName}
            onSelect={(key) =>
              show(
                `Submitted · ${platformName(key)}`,
                submitted.filter((a) => a.platform === key),
              )
            }
          />
        </Section>
        <Section title="Response rate by resume">
          <RateBars
            rows={data.by_resume}
            label="By resume"
            empty="Nothing submitted in this range."
            name={(key) => RESUMES[key] ?? key}
            onSelect={(key) =>
              show(
                `Submitted · ${RESUMES[key] ?? key}`,
                submitted.filter((a) => a.resume === key),
              )
            }
          />
        </Section>
        <Section title="Outreach replies by kind">
          <RateBars
            rows={data.by_outreach_kind}
            label="By outreach kind"
            empty="No outreach sent in this range."
            noun="replied"
          />
        </Section>
        <Section
          title="Time to response"
          description={
            timing.outreach_median_days == null
              ? undefined
              : `Outreach replies take ${timing.outreach_median_days} days at the median.`
          }
        >
          <ResponseTimeChart timing={timing} />
        </Section>
      </div>
    </>
  );
}

function Kpi({
  label,
  value,
  detail,
  onSelect,
}: {
  label: string;
  value: ReactNode;
  detail: string;
  onSelect?: () => void;
}) {
  return (
    <div className="bg-card ring-foreground/10 has-[button:hover]:bg-muted/40 relative rounded-xl p-4 ring-1">
      <dt className="text-muted-foreground text-xs">
        {onSelect ? (
          // The whole card is the target; the button's box is stretched over it.
          <button
            type="button"
            onClick={onSelect}
            className="after:focus-visible:ring-ring after:absolute after:inset-0 after:rounded-xl focus-visible:outline-none after:focus-visible:ring-2"
          >
            {label}
          </button>
        ) : (
          label
        )}
      </dt>
      <dd className="mt-1 text-2xl font-semibold tabular-nums">{value}</dd>
      <dd className="text-muted-foreground mt-0.5 text-xs">{detail}</dd>
    </div>
  );
}

function Section({
  title,
  description,
  children,
}: {
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>{title}</h2>
        </CardTitle>
        {description && <p className="text-muted-foreground text-xs">{description}</p>}
      </CardHeader>
      <CardContent>{children}</CardContent>
    </Card>
  );
}

function EmptyState() {
  return (
    <div className="flex flex-col items-center rounded-lg border border-dashed p-10 text-center">
      <ChartNoAxesColumnIcon className="text-muted-foreground mb-3 size-8" aria-hidden />
      <p className="font-medium">Nothing in this range yet</p>
      <p className="text-muted-foreground mt-1 max-w-sm text-sm">
        Charts fill in as job alerts come in and applications go out. Record what companies come
        back with on each submitted application to see response rates.
      </p>
    </div>
  );
}

function AnalyticsSkeleton() {
  return (
    <div className="space-y-6" aria-busy="true" aria-label="Loading analytics">
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-5">
        {Array.from({ length: 5 }, (_, i) => (
          <Skeleton key={i} className="h-24" />
        ))}
      </div>
      <div className="grid gap-6 lg:grid-cols-2">
        <Skeleton className="h-64" />
        <Skeleton className="h-64" />
      </div>
    </div>
  );
}
