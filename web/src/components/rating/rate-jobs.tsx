"use client";

import Link from "next/link";
import { type KeyboardEvent, useEffect, useRef, useState } from "react";

import { ErrorState } from "@/components/error-state";
import { ExternalLink } from "@/components/external-link";
import { FitScore } from "@/components/jobs/fit-score";
import { describeLocation } from "@/components/jobs/workplace";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import type { NextToRate, RateJob, RatingVerdict } from "@/lib/api/types";
import { isTypingTarget } from "@/lib/keyboard";
import { useNextToRate, useRateJob } from "@/lib/queries/ratings";

// The API keeps only the last 50 skipped ids, so sending more would be wasted.
export const SKIP_LIMIT = 50;
const REASON_MAX = 1000;

const VERDICTS: { verdict: RatingVerdict; label: string; key: string }[] = [
  { verdict: "yes", label: "Yes", key: "y" },
  { verdict: "maybe", label: "Maybe", key: "m" },
  { verdict: "no", label: "No", key: "n" },
];

export function RateJobs() {
  const [skipped, setSkipped] = useState<string[]>([]);
  const next = useNextToRate(skipped);

  if (next.isPending) return <Skeleton className="h-96 w-full" />;
  // With data in hand a failed refetch keeps the card, so a typed reason isn't lost.
  if (next.isError && !next.data) {
    return (
      <ErrorState title="Couldn’t load a job to rate." error={next.error} onRetry={next.refetch} />
    );
  }

  const { job, rated, target } = next.data;
  // While the next job loads, the old one stays up; it must not be rated or skipped twice.
  const loading = next.isFetching;

  if (!job) {
    return (
      <Finished
        rated={rated}
        target={target}
        canRestart={skipped.length > 0}
        onRestart={() => setSkipped([])}
      />
    );
  }

  return (
    <>
      {next.isError && (
        <div
          role="alert"
          className="text-muted-foreground mb-4 flex items-center gap-3 rounded-lg border p-3 text-sm"
        >
          <span>Couldn’t load the next job</span>
          <Button variant="outline" size="sm" onClick={() => next.refetch()}>
            Retry
          </Button>
        </div>
      )}
      <JobCard
        key={job.id}
        job={job}
        progress={{ rated, target }}
        busy={loading}
        onSkip={() => setSkipped((s) => [...s, job.id].slice(-SKIP_LIMIT))}
      />
    </>
  );
}

function Finished({
  rated,
  target,
  canRestart,
  onRestart,
}: Pick<NextToRate, "rated" | "target"> & { canRestart: boolean; onRestart: () => void }) {
  if (rated >= target) {
    return <p className="rounded-lg border p-6 text-sm">All rated: {rated} jobs. Thanks.</p>;
  }
  return (
    <div className="rounded-lg border p-6 text-sm">
      <p className="font-medium">Nothing left to rate right now</p>
      <p className="text-muted-foreground mt-1">
        Rated {rated} of {target}.
      </p>
      {canRestart && (
        <Button variant="outline" size="sm" className="mt-4" onClick={onRestart}>
          Start over
        </Button>
      )}
    </div>
  );
}

function JobCard({
  job,
  progress,
  busy,
  onSkip,
}: {
  job: RateJob;
  progress: Pick<NextToRate, "rated" | "target">;
  busy: boolean;
  onSkip: () => void;
}) {
  const rate = useRateJob();
  // The card is keyed by job, so the reason starts empty for each one.
  const [reason, setReason] = useState("");
  const disabled = busy || rate.isPending;

  function submit(verdict: RatingVerdict) {
    if (disabled) return;
    rate.mutate({ jobId: job.id, verdict, reason: reason.trim() || null });
  }

  // Shortcuts live on the card, not the window, so they never fire from the sidebar or a dialog.
  const rootRef = useRef<HTMLDivElement>(null);
  useEffect(() => rootRef.current?.focus({ preventScroll: true }), []);

  function onKeyDown(event: KeyboardEvent) {
    if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey) return;
    if (isTypingTarget(event.target) || disabled || event.repeat) return;

    const verdict = VERDICTS.find((v) => v.key === event.key)?.verdict;
    if (verdict) submit(verdict);
    else if (event.key === "s") onSkip();
    else return;
    event.preventDefault();
  }

  const where = describeLocation(job);

  return (
    <div
      ref={rootRef}
      tabIndex={-1}
      onKeyDown={onKeyDown}
      className="space-y-5 outline-none"
      aria-busy={busy}
    >
      <p className="text-muted-foreground text-sm">
        Rated {progress.rated} of {progress.target}
      </p>

      <section className="space-y-4 rounded-lg border p-5">
        <div>
          <h2 className="text-lg font-semibold">{job.title}</h2>
          <p className="text-muted-foreground text-sm">
            {job.company_name} · {where}
          </p>
        </div>
        <FitScore score={job.fit_score} provisional={job.fit_provisional} />

        <ReasonList title="Why it fits" items={job.reasons} />
        <ReasonList title="Red flags" items={job.red_flags} />

        {job.description ? (
          <div
            key={job.id}
            role="region"
            aria-label="Job description"
            tabIndex={0}
            className="max-h-96 overflow-auto rounded-md border p-3 text-sm leading-relaxed whitespace-pre-line"
          >
            {job.description}
          </div>
        ) : (
          <p className="text-muted-foreground text-sm">No description</p>
        )}

        <div className="flex gap-4 text-sm">
          <ExternalLink href={job.apply_url} className="underline underline-offset-4">
            View posting
          </ExternalLink>
          <Link href={`/jobs/${job.id}`} className="underline underline-offset-4">
            Open in Teky
          </Link>
        </div>
      </section>

      <Textarea
        aria-label="Reason (optional)"
        placeholder="Reason (optional)"
        maxLength={REASON_MAX}
        value={reason}
        onChange={(event) => setReason(event.target.value)}
      />

      <div className="flex flex-wrap gap-2">
        {VERDICTS.map(({ verdict, label, key }) => (
          <Button
            key={verdict}
            variant={verdict === "yes" ? "default" : "outline"}
            disabled={disabled}
            aria-keyshortcuts={key}
            onClick={() => submit(verdict)}
          >
            {label}
            <kbd aria-hidden className="text-xs opacity-60">
              {key}
            </kbd>
          </Button>
        ))}
        <Button variant="ghost" disabled={disabled} aria-keyshortcuts="s" onClick={onSkip}>
          Skip
          <kbd aria-hidden className="text-xs opacity-60">
            s
          </kbd>
        </Button>
      </div>
    </div>
  );
}

function ReasonList({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <div>
      <h3 className="text-sm font-medium">{title}</h3>
      <ul className="text-muted-foreground list-disc pl-5 text-sm">
        {items.map((item, index) => (
          <li key={index}>{item}</li>
        ))}
      </ul>
    </div>
  );
}
