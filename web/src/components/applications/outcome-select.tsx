"use client";

import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { Application, ApplicationOutcome } from "@/lib/api/types";
import { formatDate } from "@/lib/format";
import { useRecordOutcome } from "@/lib/queries/applications";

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
    </div>
  );
}
