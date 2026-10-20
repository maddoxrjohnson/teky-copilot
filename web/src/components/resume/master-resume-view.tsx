"use client";

import { useSearchParams } from "next/navigation";
import { createContext, useContext, useId, useState, type ReactNode } from "react";

import { ErrorState } from "@/components/error-state";
import { FactText } from "@/components/resume/fact-text";
import { Skeleton } from "@/components/ui/skeleton";
import type { Fact, MasterResume } from "@/lib/api/types";
import { formatDate } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useMasterResume, useResumeVersion } from "@/lib/queries/resume";

type FactDisplay = { showIds: boolean; used: Set<string> | null };
const FactDisplayContext = createContext<FactDisplay>({ showIds: false, used: null });

export function MasterResumeView() {
  const resume = useMasterResume();
  const versionId = useSearchParams().get("version");
  const version = useResumeVersion(versionId);
  const [showIds, setShowIds] = useState(false);
  const toggleId = useId();

  if (resume.isPending) return <ResumeSkeleton />;
  if (resume.isError) {
    return (
      <ErrorState
        title="Couldn’t load the master resume."
        error={resume.error}
        onRetry={resume.refetch}
      />
    );
  }

  const used = version.data ? new Set(version.data.source_fact_ids) : null;

  return (
    <FactDisplayContext value={{ showIds, used }}>
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <label htmlFor={toggleId} className="flex items-center gap-2 text-sm">
          <input
            id={toggleId}
            type="checkbox"
            checked={showIds}
            onChange={(event) => setShowIds(event.target.checked)}
            className="accent-primary size-4"
          />
          Show all fact IDs
        </label>
        <p className="text-muted-foreground text-xs">Hover or focus a line to see its ID.</p>
      </div>

      {versionId && (
        <p
          role="status"
          className="bg-muted/50 mb-4 rounded-lg border px-3 py-2 text-sm"
          aria-live="polite"
        >
          {version.isPending
            ? "Loading resume version…"
            : version.isError
              ? `Couldn’t load resume version: ${version.error.message}`
              : `Highlighting the ${version.data.source_fact_ids.length} facts used by the version tailored ${formatDate(version.data.created_at)}${version.data.verified ? "" : " (not yet verified)"}.`}
        </p>
      )}

      <Resume resume={resume.data} />
    </FactDisplayContext>
  );
}

function Resume({ resume }: { resume: MasterResume }) {
  const { contact, education, experience, projects, skills, extras } = resume;

  return (
    <article className="bg-card ring-foreground/10 max-w-3xl space-y-8 rounded-xl p-5 ring-1 sm:p-8">
      <header className="space-y-1">
        <h2 className="text-2xl font-semibold tracking-tight">{contact.name}</h2>
        <p className="text-muted-foreground flex flex-wrap gap-x-3 gap-y-1 text-sm">
          <a href={`mailto:${contact.email}`} className="hover:underline">
            {contact.email}
          </a>
          {contact.phone && <span>{contact.phone}</span>}
          {contact.location && <span>{contact.location}</span>}
          {contact.links.map((link) => (
            <a
              key={link.url}
              href={link.url}
              target="_blank"
              rel="noreferrer"
              className="hover:underline"
            >
              {link.label}
            </a>
          ))}
        </p>
      </header>

      {experience.length > 0 && (
        <Section title="Experience">
          {experience.map((entry) => (
            <Entry
              key={entry.id}
              id={entry.id}
              title={entry.role}
              subtitle={[entry.org, entry.location].filter(Boolean).join(" · ")}
              dates={`${entry.start} – ${entry.end}`}
            >
              <FactList facts={entry.bullets} />
            </Entry>
          ))}
        </Section>
      )}

      {projects.length > 0 && (
        <Section title="Projects">
          {projects.map((project) => (
            <Entry
              key={project.id}
              id={project.id}
              title={
                project.link ? (
                  <a
                    href={project.link.url}
                    target="_blank"
                    rel="noreferrer"
                    className="hover:underline"
                  >
                    {project.name}
                  </a>
                ) : (
                  project.name
                )
              }
              subtitle={project.tech.join(", ")}
            >
              <FactList facts={project.bullets} />
            </Entry>
          ))}
        </Section>
      )}

      {education.length > 0 && (
        <Section title="Education">
          {education.map((entry) => (
            <Entry
              key={`${entry.school}-${entry.degree}`}
              title={entry.degree}
              subtitle={[entry.school, entry.location, entry.gpa && `GPA ${entry.gpa}`]
                .filter(Boolean)
                .join(" · ")}
              dates={entry.start ? `${entry.start} – ${entry.end}` : entry.end}
            >
              {entry.coursework.length > 0 && (
                <>
                  <p className="text-muted-foreground mt-2 text-xs font-medium">Coursework</p>
                  <FactList facts={entry.coursework} />
                </>
              )}
            </Entry>
          ))}
        </Section>
      )}

      {Object.keys(skills).length > 0 && (
        <Section title="Skills">
          <dl className="grid gap-x-4 gap-y-1.5 text-sm sm:grid-cols-[auto_1fr]">
            {Object.entries(skills).map(([category, items]) => (
              <div key={category} className="contents">
                <dt className="font-medium">{category}</dt>
                <dd className="text-muted-foreground">{items.join(", ")}</dd>
              </div>
            ))}
          </dl>
        </Section>
      )}

      {Object.entries(extras).map(([category, facts]) => (
        <Section key={category} title={category}>
          <FactList facts={facts} />
        </Section>
      ))}
    </article>
  );
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  const id = useId();
  return (
    <section aria-labelledby={id} className="space-y-4">
      <h3
        id={id}
        className="text-muted-foreground border-b pb-1 text-xs font-semibold tracking-wider uppercase"
      >
        {title}
      </h3>
      {children}
    </section>
  );
}

function Entry({
  id,
  title,
  subtitle,
  dates,
  children,
}: {
  id?: string;
  title: ReactNode;
  subtitle?: string;
  dates?: string;
  children: ReactNode;
}) {
  return (
    <div className="group/entry">
      <div className="flex flex-wrap items-baseline justify-between gap-x-4">
        <h4 className="font-medium">
          {title}
          {id && <FactId id={id} className="group-hover/entry:opacity-100" />}
        </h4>
        {dates && <span className="text-muted-foreground text-xs tabular-nums">{dates}</span>}
      </div>
      {subtitle && <p className="text-muted-foreground text-sm">{subtitle}</p>}
      {children}
    </div>
  );
}

function FactList({ facts }: { facts: Fact[] }) {
  const { used } = useContext(FactDisplayContext);

  return (
    <ul className="mt-2 space-y-1.5 text-sm">
      {facts.map((fact) => {
        const isUsed = used?.has(fact.id);
        return (
          <li
            key={fact.id}
            // Focusable so keyboard users can reveal the id the same way hovering does.
            tabIndex={0}
            data-fact-id={fact.id}
            className={cn(
              "group/fact focus-visible:ring-ring/50 relative rounded-md py-0.5 pr-1 pl-4 outline-none before:absolute before:top-2.5 before:left-1 before:size-1 before:rounded-full before:bg-current focus-visible:ring-3",
              used && (isUsed ? "bg-emerald-500/10" : "opacity-50"),
            )}
          >
            {isUsed && <span className="sr-only">Used in this version: </span>}
            <FactText text={fact.text} />
            <FactId
              id={fact.id}
              tags={fact.tags}
              className="group-hover/fact:opacity-100 group-focus-visible/fact:opacity-100"
            />
          </li>
        );
      })}
    </ul>
  );
}

function FactId({ id, tags = [], className }: { id: string; tags?: string[]; className?: string }) {
  const { showIds } = useContext(FactDisplayContext);
  return (
    <span
      className={cn(
        "text-muted-foreground ml-2 inline-flex gap-1 align-middle text-[0.7rem] font-normal transition-opacity",
        showIds ? "opacity-100" : "opacity-0",
        className,
      )}
    >
      <code className="bg-muted rounded px-1">{id}</code>
      {tags.map((tag) => (
        <span key={tag} className="rounded border px-1">
          {tag}
        </span>
      ))}
    </span>
  );
}

function ResumeSkeleton() {
  return (
    <div aria-busy className="max-w-3xl space-y-3 rounded-xl border p-8">
      <span className="sr-only">Loading resume</span>
      <Skeleton className="h-7 w-48" />
      <Skeleton className="h-4 w-72" />
      {Array.from({ length: 8 }, (_, line) => (
        <Skeleton key={line} className="h-4 w-full" />
      ))}
    </div>
  );
}
