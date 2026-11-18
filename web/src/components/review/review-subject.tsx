import { channelLabel } from "@/components/applications/channel";
import { ChannelBadge, headline } from "@/components/outreach/badges";
import { Badge } from "@/components/ui/badge";
import type { ApplicationSubject, ReviewItem } from "@/lib/api/types";
import { plural } from "@/lib/format";

/** The thing under review: a job application or an outreach draft. */
export function ReviewSubject({ item }: { item: ReviewItem }) {
  const { subject } = item;
  if (!subject) {
    return (
      <p className="text-muted-foreground text-sm">
        The {item.kind === "outreach" ? "draft" : "application"} behind this item is gone.
      </p>
    );
  }

  if (subject.type === "outreach") {
    return (
      <div className="min-w-0 space-y-1">
        <p className="truncate font-medium">{headline(subject)}</p>
        <p className="text-muted-foreground flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
          <span>
            To {subject.contact_name} at {subject.company_name}
          </span>
          <ChannelBadge channel={subject.channel} />
        </p>
      </div>
    );
  }

  return (
    <div className="min-w-0 space-y-1">
      <p className="truncate font-medium">{subject.job_title}</p>
      <p className="text-muted-foreground flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
        <span>{subject.company_name}</span>
        <Badge variant="outline">{channelLabel(subject.channel)}</Badge>
        {subject.fit_score !== null && (
          <Badge variant="outline">fit {Math.round(subject.fit_score * 100)}%</Badge>
        )}
        <FormStatus form={subject.form} />
      </p>
    </div>
  );
}

function FormStatus({ form }: { form: ApplicationSubject["form"] }) {
  if (!form) return null;
  if (form.blockers === 0 && form.missing_required === 0 && form.to_check === 0) {
    return (
      <Badge
        variant="secondary"
        className="bg-emerald-500/15 text-emerald-800 dark:text-emerald-300"
      >
        form ready
      </Badge>
    );
  }
  const counts = [
    form.blockers && plural(form.blockers, "blocker"),
    form.missing_required && `${form.missing_required} unanswered`,
    form.to_check && `${form.to_check} to check`,
  ].filter(Boolean);
  return (
    <Badge variant="secondary" className="bg-orange-500/15 text-orange-800 dark:text-orange-300">
      form: {counts.join(", ")}
    </Badge>
  );
}
