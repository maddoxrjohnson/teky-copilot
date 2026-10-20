import type { Event, MasterResume, TailoredSnapshot } from "@/lib/api/types";

/** Kept as written, reworded, or reworded but rejected so the original went on the page. */
export type BulletChange = "kept" | "rewritten" | "fallback";

export type DiffBullet = {
  factId: string;
  /** What is on the page. */
  text: string;
  /** The master resume's wording. */
  original: string;
  change: BulletChange;
  fallbackReason: string | null;
  unreadable: boolean;
};

type Heading = { id: string; title: string; subtitle: string };

export type DiffEntry = Heading & { bullets: DiffBullet[] };

/**
 * An entry the one-page fit cut from, whole or just some of its bullets. Extras have no entries,
 * so their section stands in for one.
 */
export type DroppedEntry = Heading & {
  kind: "entry" | "section";
  whole: boolean;
  facts: { id: string; text: string }[];
};

export type ResumeDiff = {
  entries: DiffEntry[];
  dropped: DroppedEntry[];
  /** Headings the fit left off the page entirely, such as Course Projects. */
  droppedSections: string[];
};

const extrasId = (title: string) => `extras:${title}`;

/**
 * Lines a tailored version up against the master resume: the entries on the page in the order
 * tailoring ranked them, then what the one-page fit cut. The master only supplies headings and
 * the text of cut bullets, so a fact or entry it no longer has shows up under its id.
 */
export function diffResume(
  master: MasterResume,
  snapshot: TailoredSnapshot,
  unreadable: ReadonlySet<string> = new Set(),
): ResumeDiff {
  const headings = new Map<string, Heading>();
  const facts = new Map<string, { entryId: string; text: string }>();
  for (const job of master.experience) {
    headings.set(job.id, {
      id: job.id,
      title: `${job.role}, ${job.org}`,
      subtitle: `${job.start} – ${job.end}`,
    });
    for (const fact of job.bullets) facts.set(fact.id, { entryId: job.id, text: fact.text });
  }
  for (const project of master.projects) {
    headings.set(project.id, {
      id: project.id,
      title: project.name,
      subtitle: project.tech.join(", "),
    });
    for (const fact of project.bullets)
      facts.set(fact.id, { entryId: project.id, text: fact.text });
  }
  const sections = new Map<string, string>();
  for (const [title, extras] of Object.entries(master.extras)) {
    const id = extrasId(title);
    headings.set(id, { id, title, subtitle: "" });
    sections.set(id, title);
    for (const fact of extras) facts.set(fact.id, { entryId: id, text: fact.text });
  }
  const heading = (id: string) => headings.get(id) ?? { id, title: id, subtitle: "" };

  const entries = snapshot.resume.entries.map((entry): DiffEntry => ({
    ...heading(entry.entry_id),
    bullets: snapshot.bullets
      .filter((bullet) => bullet.entry_id === entry.entry_id)
      .map((bullet) => ({
        factId: bullet.fact_id,
        text: bullet.text,
        original: bullet.fact_text,
        change: bullet.fallback_reason ? "fallback" : bullet.rewritten ? "rewritten" : "kept",
        fallbackReason: bullet.fallback_reason,
        unreadable: unreadable.has(bullet.fact_id),
      })),
  }));

  const dropped = new Map<string, DroppedEntry>();
  const droppedEntry = (id: string) => {
    let entry = dropped.get(id);
    if (!entry) {
      const section = sections.get(id);
      entry = {
        ...heading(id),
        kind: section === undefined ? "entry" : "section",
        whole:
          section === undefined
            ? snapshot.dropped_entry_ids.includes(id)
            : snapshot.dropped_sections.includes(section),
        facts: [],
      };
      dropped.set(id, entry);
    }
    return entry;
  };
  for (const id of snapshot.dropped_entry_ids) droppedEntry(id);
  for (const id of snapshot.dropped_fact_ids) {
    const fact = facts.get(id);
    droppedEntry(fact?.entryId ?? "unknown").facts.push({ id, text: fact?.text ?? id });
  }

  return {
    entries,
    dropped: [...dropped.values()],
    droppedSections: snapshot.dropped_sections,
  };
}

export function countChanges({ entries, dropped }: ResumeDiff) {
  const counts = { kept: 0, rewritten: 0, fallback: 0, cut: 0 };
  for (const entry of entries) for (const bullet of entry.bullets) counts[bullet.change] += 1;
  for (const entry of dropped) counts.cut += entry.facts.length;
  return counts;
}

/**
 * Facts the ATS-readability check couldn't find in this version's PDF. Only the version's
 * `resume_tailored` event records them.
 */
export function unreadableFacts(events: Event[], versionId: string): Set<string> {
  const report = events.findLast(
    (event) => event.kind === "resume_tailored" && event.payload.resume_version_id === versionId,
  );
  const missing = report?.payload.missing_from_pdf;
  return new Set(
    Array.isArray(missing) ? missing.filter((id): id is string => typeof id === "string") : [],
  );
}
