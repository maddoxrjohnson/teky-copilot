"use client";

import { useIsMutating, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import {
  createContext,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
  type Dispatch,
  type ReactNode,
  type SetStateAction,
} from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { ExternalLink } from "@/components/external-link";
import { FactText } from "@/components/resume/fact-text";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import type { Fact, MasterResume } from "@/lib/api/types";
import { formatDate } from "@/lib/format";
import { changeBullet } from "@/lib/master-resume";
import { cn } from "@/lib/utils";
import { saveMasterKey, useSaveMasterResume } from "@/lib/queries/onboarding";
import { masterResumeQuery, useMasterResume, useResumeVersion } from "@/lib/queries/resume";
import { useAppSettings } from "@/lib/queries/settings";

type Editing = { id: string; draft: string } | null;
// canEdit is only ever set by MasterResumeView, so other users of <Resume> stay read-only.
type FactDisplay = {
  showIds: boolean;
  used: Set<string> | null;
  canEdit: boolean;
  // One line open at a time, so two edits never save over each other.
  editing: Editing;
  setEditing: Dispatch<SetStateAction<Editing>>;
};
const FactDisplayContext = createContext<FactDisplay>({
  showIds: false,
  used: null,
  canEdit: false,
  editing: null,
  setEditing: () => {},
});

export function MasterResumeView() {
  const resume = useMasterResume();
  const versionId = useSearchParams().get("version");
  const version = useResumeVersion(versionId);
  const settings = useAppSettings();
  // Waits for the settings so the demo never flashes the edit controls.
  const canEdit = settings.isSuccess && !settings.data.demo;
  const [showIds, setShowIds] = useState(false);
  const [editing, setEditing] = useState<Editing>(null);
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
    <FactDisplayContext value={{ showIds, used, canEdit, editing, setEditing }}>
      {canEdit && (
        <Button variant="outline" size="sm" className="mb-4" asChild>
          <Link href="/resume/build">Add more detail with Teky</Link>
        </Button>
      )}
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

export function Resume({ resume }: { resume: MasterResume }) {
  const { contact, education, experience, projects, skills, extras } = resume;
  const { canEdit } = useContext(FactDisplayContext);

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
            <ExternalLink key={link.url} href={link.url} className="hover:underline">
              {link.label}
            </ExternalLink>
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
              <FactList facts={entry.bullets} editable />
              {canEdit && (
                <Button variant="link" size="sm" className="mt-1 h-auto px-0" asChild>
                  <Link
                    href={`/resume/build?role=${encodeURIComponent(entry.id)}`}
                    aria-label={`Add more detail to ${entry.role} at ${entry.org}`}
                  >
                    Add more detail
                  </Link>
                </Button>
              )}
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
                  <ExternalLink href={project.link.url} className="hover:underline">
                    {project.name}
                  </ExternalLink>
                ) : (
                  project.name
                )
              }
              subtitle={project.tech.join(", ")}
            >
              <FactList facts={project.bullets} editable />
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
    <div className="group/entry" data-entry>
      <div className="flex flex-wrap items-baseline justify-between gap-x-4">
        <h4 tabIndex={-1} className="font-medium outline-none">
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

function FactList({ facts, editable = false }: { facts: Fact[]; editable?: boolean }) {
  const { used, canEdit } = useContext(FactDisplayContext);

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
            {editable && canEdit && <EditFact fact={fact} last={facts.length === 1} />}
          </li>
        );
      })}
    </ul>
  );
}

function EditFact({ fact, last }: { fact: Fact; last: boolean }) {
  const queryClient = useQueryClient();
  const save = useSaveMasterResume();
  const { editing, setEditing } = useContext(FactDisplayContext);
  const [preparing, setPreparing] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const editButton = useRef<HTMLButtonElement>(null);
  const editor = useRef<HTMLDivElement>(null);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const backToEdit = useRef(false);
  const open = editing?.id === fact.id;
  // Any save of the master, from this line or another, so two never race each other.
  const saving = useIsMutating({ mutationKey: saveMasterKey }) > 0 || preparing;

  useEffect(() => {
    if (open) textarea.current?.focus();
    else if (backToEdit.current) {
      backToEdit.current = false;
      editButton.current?.focus();
    }
  }, [open]);

  function close() {
    backToEdit.current = true;
    setProblem(null);
    // Only this line's editor: another line may have opened while this one saved.
    setEditing((current) => (current?.id === fact.id ? null : current));
  }

  async function put(text: string | null) {
    setProblem(null);
    const item = editor.current?.closest("li");
    // Where focus goes once this line is gone: a neighbouring line, else the entry's heading.
    const after = (item?.nextElementSibling ??
      item?.previousElementSibling ??
      item?.closest("[data-entry]")?.querySelector("h4")) as HTMLElement | null | undefined;
    setPreparing(true);
    try {
      // Built from the server's copy, so a change made elsewhere since isn't overwritten.
      const latest = await queryClient.fetchQuery({ ...masterResumeQuery, staleTime: 0 });
      const body = changeBullet(latest, fact.id, text);
      if (!body) {
        setProblem("This line isn’t on your resume any more. Reload the page to see what’s there.");
        return;
      }
      setPreparing(false);
      await save.mutateAsync({ body, reviewedUpload: null });
    } catch (error) {
      setProblem(`Couldn’t save: ${(error as Error).message}`);
      return;
    } finally {
      setPreparing(false);
    }
    toast.success(text === null ? "Line removed" : "Line saved");
    if (text === null) {
      setEditing((current) => (current?.id === fact.id ? null : current));
      after?.focus();
    } else close();
  }

  if (!open) {
    return (
      <Button
        ref={editButton}
        variant="ghost"
        size="xs"
        className="ml-1 opacity-0 group-focus-within/fact:opacity-100 group-hover/fact:opacity-100 focus-visible:opacity-100"
        aria-label={`Edit: ${fact.text}`}
        disabled={saving}
        onClick={() => {
          setProblem(null);
          setEditing({ id: fact.id, draft: fact.text });
        }}
      >
        Edit
      </Button>
    );
  }

  const draft = editing.draft;
  const blank = !draft.trim();
  return (
    <div ref={editor} className="mt-2 space-y-2">
      <Textarea
        ref={textarea}
        aria-label="Bullet text"
        value={draft}
        disabled={saving}
        onChange={(event) => setEditing({ id: fact.id, draft: event.target.value })}
      />
      {blank && (
        <p className="text-muted-foreground text-xs">
          A line can’t be empty. To take it out, use Remove.
        </p>
      )}
      {last && (
        <p className="text-muted-foreground text-xs">
          This is the only line here, so it can be changed but not removed.
        </p>
      )}
      {problem && (
        <p role="alert" className="text-destructive text-xs">
          {problem}
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={blank || saving} onClick={() => void put(draft.trim())}>
          Save
        </Button>
        <Button size="sm" variant="outline" disabled={saving} onClick={close}>
          Cancel
        </Button>
        <Button
          size="sm"
          variant="outline"
          className="ml-auto"
          disabled={last || saving}
          onClick={() => void put(null)}
        >
          Remove
        </Button>
      </div>
    </div>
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
