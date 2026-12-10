import type { Event } from "@/lib/api/types";
import { formatDateTime, humanize, plural, timeAgo } from "@/lib/format";
import { cn } from "@/lib/utils";

type Line = { title: string; detail?: string; tone?: "bad" | "good"; log?: string };

function describe(event: Event): Line {
  const p = event.payload;
  const text = (value: unknown) => (typeof value === "string" && value ? value : undefined);

  switch (event.kind) {
    case "created":
      return { title: "Application created" };
    case "status_changed": {
      const to = text(p.to) ?? "unknown";
      const by = text(p.actor);
      return {
        title: `${humanize(text(p.from) ?? "?")} → ${humanize(to)}`,
        detail: [text(p.reason), by && `by ${by}`].filter(Boolean).join(" · ") || undefined,
        tone: ["failed", "needs_human", "captcha", "rejected"].includes(to)
          ? "bad"
          : to === "submitted"
            ? "good"
            : undefined,
      };
    }
    case "resume_tailored": {
      const rewritten = Array.isArray(p.rewritten) ? p.rewritten.length : 0;
      return {
        title: "Resume tailored",
        detail: `${plural(rewritten, "bullet")} reworded · ${p.verified ? "verified" : "not verified"}`,
      };
    }
    case "outcome_recorded": {
      const to = text(p.to) ?? "none";
      return {
        title: to === "none" ? "Outcome cleared" : `Outcome: ${humanize(to)}`,
        detail: text(p.note),
        tone: to === "interview" || to === "offer" ? "good" : undefined,
      };
    }
    case "recorded_from_email":
      return {
        title: "Recorded from a confirmation email",
        detail: text(p.subject),
        tone: "good",
      };
    case "handoff_unfilled": {
      const fields = Array.isArray(p.fields) ? p.fields.filter((f) => typeof f === "string") : [];
      return {
        title: `Left ${plural(fields.length, "answer")} for you to fill in the window`,
        detail: fields.join(" · ") || undefined,
        tone: "bad",
      };
    }
    case "tailoring_skipped":
      return { title: "Resume on hold", detail: text(p.reason) };
    case "tailoring_failed":
      return {
        title: "Tailoring failed",
        detail: text(p.reason),
        tone: "bad",
        log: text(p.log_tail),
      };
    default:
      return { title: humanize(event.kind) };
  }
}

/** Newest first. */
export function StatusTimeline({ events }: { events: Event[] }) {
  if (!events.length) return <p className="text-muted-foreground text-sm">No activity yet.</p>;

  return (
    <ol className="space-y-4">
      {[...events].reverse().map((event) => {
        const line = describe(event);
        return (
          <li key={event.id} className="relative flex gap-3">
            <span
              aria-hidden
              className={cn(
                "mt-1.5 size-2 shrink-0 rounded-full",
                line.tone === "bad"
                  ? "bg-destructive"
                  : line.tone === "good"
                    ? "bg-emerald-500"
                    : "bg-muted-foreground/50",
              )}
            />
            <div className="min-w-0 space-y-0.5">
              <p className="text-sm font-medium first-letter:uppercase">{line.title}</p>
              {line.detail && <p className="text-muted-foreground text-xs">{line.detail}</p>}
              <time
                dateTime={event.created_at}
                title={formatDateTime(event.created_at)}
                className="text-muted-foreground text-xs"
              >
                {timeAgo(event.created_at)}
              </time>
              {line.log && (
                <details className="text-xs">
                  <summary className="text-muted-foreground cursor-pointer">Compiler log</summary>
                  <pre className="bg-muted mt-1 max-h-48 overflow-auto rounded p-2 font-mono text-[11px] whitespace-pre-wrap">
                    {line.log}
                  </pre>
                </details>
              )}
            </div>
          </li>
        );
      })}
    </ol>
  );
}
