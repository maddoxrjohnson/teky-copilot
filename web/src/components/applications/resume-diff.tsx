import type { ReactNode } from "react";

import { Badge } from "@/components/ui/badge";
import {
  countChanges,
  type BulletChange,
  type DiffEntry,
  type TailorReport,
} from "@/lib/resume-diff";
import { cn } from "@/lib/utils";

const CHANGE: Record<BulletChange, { label: string; row: string; text?: string; badge?: string }> =
  {
    kept: { label: "Kept", row: "border-transparent" },
    reworded: {
      label: "Reworded",
      row: "border-amber-500 bg-amber-500/5",
      badge: "bg-amber-500/15 text-amber-800 dark:text-amber-300",
    },
    reverted: {
      label: "Rewrite reverted",
      row: "border-sky-500/60",
      badge: "bg-sky-500/15 text-sky-800 dark:text-sky-300",
    },
    cut: {
      label: "Cut to fit one page",
      row: "border-destructive/60",
      text: "text-muted-foreground line-through decoration-destructive/60",
      badge: "bg-destructive/10 text-destructive",
    },
    unused: { label: "Not used", row: "border-transparent", text: "text-muted-foreground" },
  };

export function ResumeDiff({
  entries,
  report,
}: {
  entries: DiffEntry[];
  report: TailorReport | null;
}) {
  const counts = countChanges(entries);
  const shown = entries.filter((e) => e.change !== "unused");
  const unused = entries.filter((e) => e.change === "unused");

  return (
    <div className="space-y-6">
      <ul className="flex flex-wrap gap-2 text-xs" aria-label="Summary of changes">
        {(Object.keys(CHANGE) as BulletChange[]).map((change) => (
          <li key={change}>
            <Badge variant="outline" className={CHANGE[change].badge}>
              {counts[change]} {CHANGE[change].label.toLowerCase()}
            </Badge>
          </li>
        ))}
      </ul>

      {report === null ? (
        <Note>
          No tailoring report was found for this version, so rewordings and one-page cuts can’t be
          told apart from facts that were simply not used.
        </Note>
      ) : (
        counts.reworded > 0 && (
          <Note>
            The API doesn’t return the tailored wording yet. Reworded bullets show the master fact
            they came from; check the PDF for the final text.
          </Note>
        )
      )}

      {shown.map((entry) => (
        <EntryDiff key={entry.id} entry={entry} />
      ))}

      {unused.length > 0 && (
        <details>
          <summary className="text-muted-foreground hover:text-foreground cursor-pointer text-sm">
            {unused.length} {unused.length === 1 ? "entry" : "entries"} not used for this job
          </summary>
          <div className="mt-4 space-y-6">
            {unused.map((entry) => (
              <EntryDiff key={entry.id} entry={entry} />
            ))}
          </div>
        </details>
      )}
    </div>
  );
}

function EntryDiff({ entry }: { entry: DiffEntry }) {
  const headingId = `entry-${entry.id}`;
  return (
    <section aria-labelledby={headingId} className="space-y-2">
      <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
        <h3
          id={headingId}
          className={cn(
            "text-sm font-semibold",
            entry.change !== "included" && "text-muted-foreground",
          )}
        >
          {entry.title}
        </h3>
        {entry.subtitle && <span className="text-muted-foreground text-xs">{entry.subtitle}</span>}
        {entry.change === "cut" && (
          <Badge variant="destructive" className="ml-auto">
            Whole entry cut to fit one page
          </Badge>
        )}
      </div>
      <ul className="space-y-1">
        {entry.bullets.map((bullet) => {
          const change = CHANGE[bullet.change];
          return (
            <li
              key={bullet.id}
              data-change={bullet.change}
              className={cn("rounded-r border-l-2 py-1.5 pr-2 pl-3 text-sm", change.row)}
            >
              <div className="flex flex-col gap-1 sm:flex-row sm:items-start sm:gap-3">
                <p className={cn("flex-1 leading-relaxed", change.text)}>
                  {!change.badge && <span className="sr-only">{change.label}: </span>}
                  {bullet.text}
                </p>
                <div className="flex shrink-0 flex-wrap gap-1">
                  {change.badge && (
                    <Badge variant="secondary" className={change.badge}>
                      {change.label}
                    </Badge>
                  )}
                  {bullet.unreadable && <Badge variant="destructive">Not readable in PDF</Badge>}
                </div>
              </div>
              {bullet.violations.length > 0 && (
                <ul className="text-muted-foreground mt-1 list-disc pl-4 text-xs">
                  {bullet.violations.map((v) => (
                    <li key={v}>{v}</li>
                  ))}
                </ul>
              )}
            </li>
          );
        })}
      </ul>
    </section>
  );
}

function Note({ children }: { children: ReactNode }) {
  return (
    <p className="bg-muted/60 text-muted-foreground rounded-md px-3 py-2 text-xs">{children}</p>
  );
}
