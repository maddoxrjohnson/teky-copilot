import { Badge } from "@/components/ui/badge";
import type { ApplicationStatus } from "@/lib/api/types";
import { humanize } from "@/lib/format";
import { cn } from "@/lib/utils";

const TONE: Partial<Record<ApplicationStatus, string>> = {
  pending_review: "bg-amber-500/15 text-amber-800 dark:text-amber-300",
  needs_human: "bg-orange-500/15 text-orange-800 dark:text-orange-300",
  captcha: "bg-orange-500/15 text-orange-800 dark:text-orange-300",
  approved: "bg-sky-500/15 text-sky-800 dark:text-sky-300",
  submitting: "bg-sky-500/15 text-sky-800 dark:text-sky-300",
  submitted: "bg-emerald-500/15 text-emerald-800 dark:text-emerald-300",
  failed: "bg-destructive/10 text-destructive",
  rejected: "bg-muted text-muted-foreground",
  withdrawn: "bg-muted text-muted-foreground",
};

export function ApplicationStatusBadge({ status }: { status: ApplicationStatus }) {
  return (
    <Badge variant="secondary" className={cn("capitalize", TONE[status])}>
      {humanize(status)}
    </Badge>
  );
}
