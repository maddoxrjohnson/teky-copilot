"use client";

import { ExternalLinkIcon, RefreshCwIcon } from "lucide-react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { useEffect, useId, useState } from "react";

import { ErrorState } from "@/components/error-state";
import { ExternalLink } from "@/components/external-link";
import { Pagination } from "@/components/pagination";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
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
import type { QueryOf } from "@/lib/api/types";
import { formatDate } from "@/lib/format";
import { usePageParam } from "@/lib/hooks/use-page-param";
import { useSetSearchParams } from "@/lib/hooks/use-set-search-params";
import { useCompanyNames } from "@/lib/queries/companies";
import { useJobs, useRecheckJobs, useRescoreJobs } from "@/lib/queries/jobs";

import { AddDescriptionDialog, needsDescription } from "./add-description";
import { FitScore } from "./fit-score";
import { JobPlatforms } from "./platform-badge";
import { describeLocation } from "./workplace";

export const JOBS_PAGE_SIZE = 25;

const fitOptions = ["50", "60", "70", "80", "90"];
const statusOptions = [
  { value: "open", label: "Open" },
  { value: "closed", label: "Closed" },
  { value: "all", label: "All" },
];

const viewOptions = [
  { value: "all", label: "All jobs" },
  { value: "needs_description", label: "Needs description" },
];

type Filters = {
  q: string;
  minFit: string | null;
  status: string;
  view: string;
  described: boolean;
};

function readFilters(params: URLSearchParams): Filters {
  const minFit = params.get("min_fit");
  return {
    q: params.get("q") ?? "",
    minFit: minFit && fitOptions.includes(minFit) ? minFit : null,
    status: params.get("status") ?? "open",
    view: params.get("view") === "needs_description" ? "needs_description" : "all",
    described: params.get("described") === "1",
  };
}

function toQuery(
  { q, minFit, status, view, described }: Filters,
  offset: number,
): QueryOf<"/api/jobs"> {
  return {
    limit: JOBS_PAGE_SIZE,
    offset,
    ...(q && { q }),
    ...(minFit && { min_fit_score: Number(minFit) / 100 }),
    ...((status === "open" || status === "closed") && { status }),
    ...(view === "needs_description" && { needs_description: true }),
    // That view is all provisional jobs, so the two would contradict.
    ...(described && view !== "needs_description" && { described_only: true }),
  };
}

export function JobsBrowser() {
  const searchParams = useSearchParams();
  const setParams = useSetSearchParams();
  const filters = readFilters(searchParams);
  const { offset, setOffset } = usePageParam(JOBS_PAGE_SIZE);
  const jobs = useJobs(toQuery(filters, offset));
  const companies = useCompanyNames();
  const router = useRouter();

  const [search, setSearch] = useState(filters.q);
  const [urlQ, setUrlQ] = useState(filters.q);
  const searchId = useId();

  // ?q= changed under the page (a link, back/forward): show it rather than debounce the old
  // input back over it. A change this input made already matches what's typed.
  if (filters.q !== urlQ) {
    setUrlQ(filters.q);
    if (filters.q !== search.trim()) setSearch(filters.q);
  }

  useEffect(() => {
    const q = search.trim();
    if (q === filters.q) return;
    const timer = setTimeout(() => setParams({ q, page: null }), 300);
    return () => clearTimeout(timer);
  }, [search, filters.q, setParams]);

  const waiting = filters.view === "needs_description";
  const filtered =
    filters.q !== "" ||
    filters.minFit !== null ||
    filters.status !== "open" ||
    waiting ||
    filters.described;

  function clearFilters() {
    setSearch("");
    setParams({ q: null, min_fit: null, status: null, view: null, described: null, page: null });
  }

  return (
    <div className="space-y-4">
      <form
        role="search"
        className="flex flex-wrap items-end gap-3"
        onSubmit={(event) => {
          event.preventDefault();
          setParams({ q: search.trim(), page: null });
        }}
      >
        <div className="grid w-full gap-1.5 sm:w-72">
          <Label htmlFor={searchId}>Search titles</Label>
          <Input
            id={searchId}
            type="search"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="e.g. backend, platform"
            maxLength={200}
          />
        </div>
        <FilterSelect
          label="Minimum fit"
          value={filters.minFit ?? "any"}
          onValueChange={(value) =>
            setParams({ min_fit: value === "any" ? null : value, page: null })
          }
          options={[
            { value: "any", label: "Any" },
            ...fitOptions.map((value) => ({ value, label: `${value}%+` })),
          ]}
        />
        <FilterSelect
          label="Status"
          value={filters.status}
          onValueChange={(value) =>
            setParams({ status: value === "open" ? null : value, page: null })
          }
          options={statusOptions}
        />
        <FilterSelect
          label="Show"
          value={filters.view}
          onValueChange={(value) =>
            setParams({ view: value === "all" ? null : value, described: null, page: null })
          }
          options={viewOptions}
        />
        {!waiting && (
          <label className="flex h-8 items-center gap-2 text-sm">
            <input
              type="checkbox"
              checked={filters.described}
              onChange={(event) =>
                setParams({ described: event.target.checked ? "1" : null, page: null })
              }
              className="accent-primary size-4"
            />
            Described only
          </label>
        )}
        {filtered && (
          <Button type="button" variant="ghost" onClick={clearFilters}>
            Clear filters
          </Button>
        )}
        <RescoreButton />
      </form>

      {waiting && (
        <div className="flex flex-wrap items-start justify-between gap-3">
          <p className="text-muted-foreground max-w-prose text-sm">
            Alert emails name a job but leave out its description, and Teky never opens the boards
            they link to. These are scored from the title alone, best first. Add a description, by
            pasting it or with the extension’s “Send this job to Teky”, and Teky rescores the job
            and applies if it fits.
          </p>
          <RecheckButton />
        </div>
      )}

      {jobs.isError ? (
        <ErrorState title="Couldn’t load jobs." error={jobs.error} onRetry={jobs.refetch} />
      ) : (
        <div className="rounded-lg border" aria-busy={jobs.isFetching}>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="w-28">Fit</TableHead>
                <TableHead>Title</TableHead>
                <TableHead>Company</TableHead>
                <TableHead className="hidden md:table-cell">Location</TableHead>
                <TableHead className="hidden lg:table-cell">Platform</TableHead>
                <TableHead className="hidden sm:table-cell">Posted</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {jobs.isPending ? (
                Array.from({ length: 6 }, (_, row) => (
                  <TableRow key={row}>
                    {Array.from({ length: 6 }, (_, cell) => (
                      <TableCell key={cell} className={cell > 2 ? "hidden md:table-cell" : ""}>
                        <Skeleton className="h-4 w-full max-w-40" />
                      </TableCell>
                    ))}
                  </TableRow>
                ))
              ) : jobs.data.items.length === 0 ? (
                <TableRow>
                  <TableCell colSpan={6} className="text-muted-foreground h-32 text-center">
                    {waiting
                      ? "No job is waiting for a description."
                      : filtered
                        ? "No jobs match these filters."
                        : "No jobs discovered yet."}
                  </TableCell>
                </TableRow>
              ) : (
                jobs.data.items.map((job) => (
                  <TableRow
                    key={job.id}
                    className="cursor-pointer"
                    // The title link is the keyboard path; this just widens the click target.
                    onClick={(event) => {
                      const target = event.target as HTMLElement;
                      // Clicks in the description dialog bubble here through its portal.
                      if (!event.currentTarget.contains(target)) return;
                      if (target.closest("a, button")) return;
                      router.push(`/jobs/${job.id}`);
                    }}
                  >
                    <TableCell>
                      <FitScore score={job.fit_score} provisional={job.fit_provisional} />
                    </TableCell>
                    <TableCell className="max-w-72 font-medium whitespace-normal">
                      <Link
                        href={`/jobs/${job.id}`}
                        className="focus-visible:ring-ring/50 rounded-sm hover:underline focus-visible:ring-3 focus-visible:outline-none"
                      >
                        {job.title}
                      </Link>
                      {job.closed_at && (
                        <span className="text-muted-foreground ml-2 text-xs font-normal">
                          Closed
                        </span>
                      )}
                      {needsDescription(job) && (
                        <div className="mt-1 flex flex-wrap items-center gap-2 font-normal">
                          <span className="text-muted-foreground text-xs">Needs description</span>
                          {/* A plain link: the user opens the listing; Teky never fetches it. */}
                          <Button variant="outline" size="xs" asChild>
                            <ExternalLink href={job.apply_url}>
                              Open listing
                              <ExternalLinkIcon aria-hidden />
                            </ExternalLink>
                          </Button>
                          <AddDescriptionDialog job={job} />
                        </div>
                      )}
                    </TableCell>
                    <TableCell className="text-muted-foreground">
                      {companies.data?.get(job.company_id) ?? "—"}
                    </TableCell>
                    <TableCell className="text-muted-foreground hidden md:table-cell">
                      {describeLocation(job)}
                    </TableCell>
                    <TableCell className="hidden lg:table-cell">
                      <JobPlatforms job={job} />
                    </TableCell>
                    <TableCell className="text-muted-foreground hidden sm:table-cell">
                      {job.posted_at ? formatDate(job.posted_at) : "—"}
                    </TableCell>
                  </TableRow>
                ))
              )}
            </TableBody>
          </Table>
        </div>
      )}

      {jobs.data && (
        <Pagination
          label="Jobs pages"
          total={jobs.data.total}
          limit={JOBS_PAGE_SIZE}
          offset={offset}
          onOffsetChange={setOffset}
        />
      )}
    </div>
  );
}

function FilterSelect({
  label,
  value,
  onValueChange,
  options,
}: {
  label: string;
  value: string;
  onValueChange: (value: string) => void;
  options: { value: string; label: string }[];
}) {
  const id = useId();
  return (
    <div className="grid gap-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Select value={value} onValueChange={onValueChange}>
        <SelectTrigger id={id} className="min-w-28">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {options.map((option) => (
            <SelectItem key={option.value} value={option.value}>
              {option.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}

function RecheckButton() {
  const recheck = useRecheckJobs();
  return (
    <Button variant="outline" onClick={() => recheck.mutate()} disabled={recheck.isPending}>
      <RefreshCwIcon aria-hidden className={recheck.isPending ? "animate-spin" : undefined} />
      Re-check company sites
    </Button>
  );
}

// For after an edit to profile.yaml or preferences.yaml: scores are only worked out once.
function RescoreButton() {
  const rescore = useRescoreJobs();
  return (
    <Button
      type="button"
      variant="outline"
      className="ml-auto"
      onClick={() => rescore.mutate()}
      disabled={rescore.isPending}
      title="After you change your profile or preferences"
    >
      <RefreshCwIcon aria-hidden className={rescore.isPending ? "animate-spin" : undefined} />
      Rescore jobs
    </Button>
  );
}
