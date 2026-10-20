import { ExternalLinkIcon } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { JobDetail } from "@/lib/api/types";
import { formatDateTime } from "@/lib/format";

export function JobSummary({ job }: { job: JobDetail }) {
  return (
    <div className="space-y-4">
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-2 text-sm">
        <dt className="text-muted-foreground">Company</dt>
        <dd>{job.company.name}</dd>
        <dt className="text-muted-foreground">Location</dt>
        <dd className="capitalize">{[job.location, job.workplace].filter(Boolean).join(" · ")}</dd>
        {job.fit_score !== null && (
          <>
            <dt className="text-muted-foreground">Fit</dt>
            <dd>
              <Badge variant="outline">{Math.round(job.fit_score * 100)}%</Badge>
            </dd>
          </>
        )}
        {job.posted_at && (
          <>
            <dt className="text-muted-foreground">Posted</dt>
            <dd>{formatDateTime(job.posted_at)}</dd>
          </>
        )}
        {job.closed_at && (
          <>
            <dt className="text-muted-foreground">Closed</dt>
            <dd className="text-destructive">{formatDateTime(job.closed_at)}</dd>
          </>
        )}
      </dl>
      <Button variant="outline" size="sm" asChild>
        <a href={job.apply_url} target="_blank" rel="noreferrer">
          <ExternalLinkIcon aria-hidden />
          View posting
          <span className="sr-only">(opens in a new tab)</span>
        </a>
      </Button>
      {job.description && (
        <details className="group text-sm">
          <summary className="text-muted-foreground hover:text-foreground cursor-pointer">
            Job description
          </summary>
          <p className="mt-2 max-h-96 overflow-auto leading-relaxed whitespace-pre-line">
            {job.description}
          </p>
        </details>
      )}
    </div>
  );
}
