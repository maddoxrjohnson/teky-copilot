"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";

import { ErrorState } from "@/components/error-state";
import { Pagination } from "@/components/pagination";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { Application, ApplicationStatus } from "@/lib/api/types";
import { humanize, timeAgo } from "@/lib/format";
import { usePageParam } from "@/lib/hooks/use-page-param";
import { useSetSearchParams } from "@/lib/hooks/use-set-search-params";
import { useApplications } from "@/lib/queries/applications";

import { ApplicationStatusBadge } from "./application-status-badge";
import { channelLabel } from "./channel";

const PAGE_SIZE = 25;

const STATUSES: ApplicationStatus[] = [
  "pending_review",
  "needs_human",
  "captcha",
  "approved",
  "submitting",
  "submitted",
  "failed",
  "matched",
  "tailored",
  "discovered",
  "rejected",
  "withdrawn",
];

export function ApplicationsBrowser() {
  const searchParams = useSearchParams();
  const setParams = useSetSearchParams();
  const status = STATUSES.find((s) => s === searchParams.get("status"));
  const practice = searchParams.get("practice") === "true";
  const { offset, setOffset } = usePageParam(PAGE_SIZE);
  const applications = useApplications({
    limit: PAGE_SIZE,
    offset,
    ...(status && { status }),
    ...(practice && { practice }),
  });

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-2">
        <Label htmlFor="application-practice">Show</Label>
        <Select
          value={practice ? "practice" : "real"}
          onValueChange={(value) =>
            setParams({ practice: value === "practice" ? "true" : null, page: null })
          }
        >
          <SelectTrigger id="application-practice" className="w-44">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="real">Real applications</SelectItem>
            <SelectItem value="practice">Practice runs</SelectItem>
          </SelectContent>
        </Select>
        <Label htmlFor="application-status">Status</Label>
        <Select
          value={status ?? "all"}
          onValueChange={(value) =>
            setParams({ status: value === "all" ? null : value, page: null })
          }
        >
          <SelectTrigger id="application-status" className="w-44">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="all">All</SelectItem>
            {STATUSES.map((s) => (
              <SelectItem key={s} value={s} className="capitalize">
                {humanize(s)}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>

      {applications.isError ? (
        <ErrorState
          title="Couldn’t load applications."
          error={applications.error}
          onRetry={applications.refetch}
        />
      ) : (
        <>
          <div className="rounded-lg border" aria-busy={applications.isFetching}>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Job</TableHead>
                  <TableHead className="hidden sm:table-cell">Location</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="hidden sm:table-cell">Channel</TableHead>
                  <TableHead className="hidden md:table-cell">Updated</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {applications.isPending ? (
                  [0, 1, 2].map((i) => (
                    <TableRow key={i}>
                      <TableCell colSpan={5}>
                        <Skeleton className="h-5 w-full" />
                      </TableCell>
                    </TableRow>
                  ))
                ) : applications.data.items.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={5} className="text-muted-foreground py-10 text-center">
                      {practice
                        ? `No ${status ? `${humanize(status)} ` : ""}practice runs.`
                        : status
                          ? `No ${humanize(status)} applications.`
                          : "No applications yet."}
                    </TableCell>
                  </TableRow>
                ) : (
                  applications.data.items.map((application) => (
                    <ApplicationRow
                      key={application.id}
                      application={application}
                      from={searchParams.toString()}
                    />
                  ))
                )}
              </TableBody>
            </Table>
          </div>
          {applications.data && (
            <Pagination
              total={applications.data.total}
              limit={PAGE_SIZE}
              offset={offset}
              label="Applications pages"
              onOffsetChange={setOffset}
            />
          )}
        </>
      )}
    </div>
  );
}

function ApplicationRow({ application, from }: { application: Application; from: string }) {
  const { job } = application;

  return (
    <TableRow>
      <TableCell className="max-w-0 min-w-48">
        <Link
          href={
            from
              ? `/applications/${application.id}?${new URLSearchParams({ from })}`
              : `/applications/${application.id}`
          }
          className="focus-visible:ring-ring/50 block truncate rounded-sm font-medium hover:underline focus-visible:ring-3 focus-visible:outline-none"
        >
          {job.title}
        </Link>
        <span className="text-muted-foreground block truncate text-xs">{job.company_name}</span>
      </TableCell>
      <TableCell
        className="hidden max-w-48 truncate sm:table-cell"
        title={job.location ?? undefined}
      >
        {job.location ?? <span className="text-muted-foreground">—</span>}
      </TableCell>
      <TableCell>
        <ApplicationStatusBadge status={application.status} />
      </TableCell>
      <TableCell className="hidden sm:table-cell">{channelLabel(application.channel)}</TableCell>
      <TableCell className="text-muted-foreground hidden md:table-cell">
        <time dateTime={application.updated_at}>{timeAgo(application.updated_at)}</time>
      </TableCell>
    </TableRow>
  );
}
