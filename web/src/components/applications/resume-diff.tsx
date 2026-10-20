import type { ReactNode } from "react";

import { FactText } from "@/components/resume/fact-text";
import { Badge } from "@/components/ui/badge";
import {
  countChanges,
  type DiffBullet,
  type DiffEntry,
  type DroppedEntry,
  type ResumeDiff as Diff,
} from "@/lib/resume-diff";
import { plainText } from "@/lib/code-spans";
import { cn } from "@/lib/utils";
import { diffWords } from "@/lib/word-diff";

const TONE = {
  rewritten: "bg-amber-500/15 text-amber-800 dark:text-amber-300",
  fallback: "bg-sky-500/15 text-sky-800 dark:text-sky-300",
  cut: "bg-destructive/10 text-destructive",
};

const SUMMARY = [
  { key: "kept", label: "kept as written" },
  { key: "rewritten", label: "rewritten", tone: TONE.rewritten },
  { key: "fallback", label: "fell back to the original", tone: TONE.fallback },
  { key: "cut", label: "cut to fit one page", tone: TONE.cut },
] as const;

export function ResumeDiff({ diff }: { diff: Diff }) {
  const counts = countChanges(diff);

  return (
    <div className="space-y-6">
      <ul className="flex flex-wrap gap-2 text-xs" aria-label="Summary of changes">
        {SUMMARY.map((item) => (
          <li key={item.key}>
            <Badge variant="outline" className={"tone" in item ? item.tone : undefined}>
              {counts[item.key]} {item.label}
            </Badge>
          </li>
        ))}
      </ul>

      {diff.entries.map((entry) => (
        <section key={entry.id} aria-labelledby={`entry-${entry.id}`} className="space-y-2">
          <EntryHeading id={`entry-${entry.id}`} entry={entry} />
          <ul className="space-y-1">
            {entry.bullets.map((bullet) => (
              <BulletDiff key={bullet.factId} bullet={bullet} />
            ))}
          </ul>
        </section>
      ))}

      {diff.dropped.length > 0 && (
        <section aria-labelledby="resume-dropped" className="space-y-4 border-t pt-4">
          <div>
            <h3 id="resume-dropped" className="text-sm font-semibold">
              Cut to fit one page
            </h3>
            <p className="text-muted-foreground text-xs">
              Tailoring picked these, but they didn’t fit. They are shown as the master resume words
              them.
            </p>
            {diff.droppedSections.length > 0 && (
              <p className="mt-1 text-xs">
                Whole sections left off: {diff.droppedSections.join(", ")}
              </p>
            )}
          </div>
          {diff.dropped.map((entry) => (
            <DroppedDiff key={entry.id} entry={entry} />
          ))}
        </section>
      )}
    </div>
  );
}

function EntryHeading({
  id,
  entry,
  level = "h3",
  children,
}: {
  id: string;
  entry: DiffEntry | DroppedEntry;
  level?: "h3" | "h4";
  children?: ReactNode;
}) {
  const Heading = level;
  return (
    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1">
      <Heading id={id} className="text-sm font-semibold">
        {entry.title}
      </Heading>
      {entry.subtitle && <span className="text-muted-foreground text-xs">{entry.subtitle}</span>}
      {children}
    </div>
  );
}

function BulletDiff({ bullet }: { bullet: DiffBullet }) {
  return (
    <li
      data-change={bullet.change}
      className={cn(
        "rounded-r border-l-2 py-1.5 pr-2 pl-3 text-sm",
        bullet.change === "rewritten" && "border-amber-500 bg-amber-500/5",
        bullet.change === "fallback" && "border-sky-500/60",
        bullet.change === "kept" && "border-transparent",
      )}
    >
      {bullet.change === "rewritten" ? (
        <SideBySide before={plainText(bullet.original)} after={plainText(bullet.text)} />
      ) : (
        <p className="leading-relaxed">
          {bullet.change === "kept" && <span className="sr-only">Kept as written: </span>}
          <FactText text={bullet.text} />
        </p>
      )}
      <div className="mt-1 flex flex-wrap items-center gap-1 empty:hidden">
        {bullet.change === "rewritten" && (
          <Badge variant="secondary" className={TONE.rewritten}>
            Rewritten
          </Badge>
        )}
        {bullet.change === "fallback" && (
          <Badge variant="secondary" className={TONE.fallback}>
            Fallback
          </Badge>
        )}
        {bullet.unreadable && <Badge variant="destructive">Not readable in PDF</Badge>}
      </div>
      {bullet.fallbackReason && (
        <p className="text-muted-foreground mt-1 text-xs">
          Rewrite rejected, so the original went on the page: {bullet.fallbackReason}
        </p>
      )}
    </li>
  );
}

/** The master wording and the rewrite next to each other, with the words that changed marked. */
function SideBySide({ before, after }: { before: string; after: string }) {
  const sides = diffWords(before, after);
  return (
    <div className="grid gap-2 sm:grid-cols-2 sm:gap-4">
      <div>
        <p className="text-muted-foreground text-[11px] font-medium tracking-wide uppercase">
          Original
        </p>
        <p className="leading-relaxed">
          {sides.before.map((segment, index) =>
            segment.changed ? (
              <del key={index} className="bg-destructive/15 decoration-destructive/60 rounded-sm">
                {segment.text}
              </del>
            ) : (
              <span key={index}>{segment.text}</span>
            ),
          )}
        </p>
      </div>
      <div>
        <p className="text-muted-foreground text-[11px] font-medium tracking-wide uppercase">
          On the page
        </p>
        <p className="leading-relaxed">
          {sides.after.map((segment, index) =>
            segment.changed ? (
              <ins key={index} className="rounded-sm bg-emerald-500/20 no-underline">
                {segment.text}
              </ins>
            ) : (
              <span key={index}>{segment.text}</span>
            ),
          )}
        </p>
      </div>
    </div>
  );
}

function DroppedDiff({ entry }: { entry: DroppedEntry }) {
  return (
    <section aria-labelledby={`dropped-${entry.id}`} className="space-y-2">
      <EntryHeading id={`dropped-${entry.id}`} entry={entry} level="h4">
        {entry.whole && (
          <Badge variant="destructive" className="ml-auto">
            {entry.kind === "section" ? "Whole section cut" : "Whole entry cut"}
          </Badge>
        )}
      </EntryHeading>
      <ul className="space-y-1">
        {entry.facts.map((fact) => (
          <li
            key={fact.id}
            data-change="cut"
            className="border-destructive/60 text-muted-foreground decoration-destructive/60 rounded-r border-l-2 py-1.5 pr-2 pl-3 text-sm line-through"
          >
            <span className="sr-only">Cut: </span>
            <FactText text={fact.text} />
          </li>
        ))}
      </ul>
    </section>
  );
}
