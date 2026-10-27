"use client";

import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { INTERVIEW_KINDS } from "@/components/analytics/breakdown-sheet";
import type { Application, ApplicationOutcome, InterviewKind } from "@/lib/api/types";
import { formatDate } from "@/lib/format";
import { useRecordInterview, useRecordOutcome } from "@/lib/queries/applications";

const OUTCOMES: { value: ApplicationOutcome; label: string }[] = [
  { value: "none", label: "No response yet" },
  { value: "rejected", label: "Rejected" },
  { value: "interview", label: "Interview" },
  { value: "offer", label: "Offer" },
];

/** What the company came back with, for analytics; only a submitted application has one. */
export function OutcomeSelect({ application }: { application: Application }) {
  const record = useRecordOutcome(application.id);
  const id = `outcome-${application.id}`;

  return (
    <div className="space-y-2">
      <Label htmlFor={id}>Outcome</Label>
      <Select
        value={application.outcome}
        onValueChange={(value) => record.mutate(value as ApplicationOutcome)}
        disabled={record.isPending}
      >
        <SelectTrigger id={id} className="w-full">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {OUTCOMES.map((outcome) => (
            <SelectItem key={outcome.value} value={outcome.value}>
              {outcome.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {application.outcome_at && (
        <p className="text-muted-foreground text-xs">
          Recorded {formatDate(application.outcome_at)}
        </p>
      )}
      <InterviewStageSelect application={application} />
    </div>
  );
}

const STAGES = Object.entries(INTERVIEW_KINDS).filter(([kind]) => kind !== "unspecified");

/** Adds a stage of interviewing; emails from the company add theirs on their own. */
function InterviewStageSelect({ application }: { application: Application }) {
  const record = useRecordInterview(application.id);
  const id = `interview-${application.id}`;
  if (application.outcome === "rejected" || application.outcome === "offer") return null;

  return (
    <div className="space-y-2 pt-2">
      <Label htmlFor={id}>Add interview stage</Label>
      <Select
        // Always back to the prompt: each pick records another stage.
        value=""
        onValueChange={(value) => record.mutate(value as InterviewKind)}
        disabled={record.isPending}
      >
        <SelectTrigger id={id} className="w-full">
          <SelectValue placeholder="Online assessment, phone screen…" />
        </SelectTrigger>
        <SelectContent>
          {STAGES.map(([kind, label]) => (
            <SelectItem key={kind} value={kind}>
              {label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}
