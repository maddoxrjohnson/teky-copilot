import type { Event, MasterResume, ResumeVersion } from "@/lib/api/types";

/**
 * What tailoring did to one master fact:
 * kept as written, reworded, reworded then reverted by the guard, cut to fit one page, or never
 * picked for this job.
 */
export type BulletChange = "kept" | "reworded" | "reverted" | "cut" | "unused";

export type DiffBullet = {
  id: string;
  text: string;
  change: BulletChange;
  unreadable: boolean;
  violations: string[];
};

export type DiffEntry = {
  id: string;
  title: string;
  subtitle: string;
  change: "included" | "cut" | "unused";
  bullets: DiffBullet[];
};

/** The payload of a `resume_tailored` event, read defensively since events are untyped JSON. */
export type TailorReport = {
  versionId: string;
  attempts: number | null;
  rewritten: string[];
  reverted: string[];
  droppedFactIds: string[];
  droppedEntryIds: string[];
  missingFromPdf: string[];
  violations: { factId: string | null; kind: string; detail: string }[];
};

/** The latest resume_tailored report for this version, or null. */
export function findTailorReport(events: Event[], versionId: string): TailorReport | null {
  const reports = events.filter((e) => e.kind === "resume_tailored").map(parseReport);
  return reports.findLast((r) => r.versionId === versionId) ?? null;
}

function parseReport(event: Event): TailorReport {
  const p = event.payload;
  return {
    versionId: typeof p.resume_version_id === "string" ? p.resume_version_id : "",
    attempts: typeof p.attempts === "number" ? p.attempts : null,
    rewritten: strings(p.rewritten),
    reverted: strings(p.reverted),
    droppedFactIds: strings(p.dropped_fact_ids),
    droppedEntryIds: strings(p.dropped_entry_ids),
    missingFromPdf: strings(p.missing_from_pdf),
    violations: (Array.isArray(p.violations) ? p.violations : []).flatMap((v) =>
      v && typeof v === "object"
        ? [
            {
              factId: typeof v.fact_id === "string" ? v.fact_id : null,
              kind: String(v.kind ?? "violation"),
              detail: String(v.detail ?? ""),
            },
          ]
        : [],
    ),
  };
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

const ENTRY_ORDER = { included: 0, cut: 1, unused: 2 } as const;
const BULLET_ORDER: Record<BulletChange, number> = {
  kept: 0,
  reworded: 0,
  reverted: 0,
  cut: 1,
  unused: 2,
};

/**
 * Lines up every experience and project fact in the master resume against a tailored version.
 * Entries and bullets on the page come first, in the order tailoring ranked them.
 */
export function diffResume(
  master: MasterResume,
  version: ResumeVersion,
  report: TailorReport | null,
): DiffEntry[] {
  const rank = new Map(version.source_fact_ids.map((id, index) => [id, index]));
  const rewritten = new Set(report?.rewritten);
  const reverted = new Set(report?.reverted);
  const dropped = new Set(report?.droppedFactIds);
  const droppedEntries = new Set(report?.droppedEntryIds);
  const unreadable = new Set(report?.missingFromPdf);

  function changeOf(id: string): BulletChange {
    if (rank.has(id)) {
      if (rewritten.has(id)) return "reworded";
      if (reverted.has(id)) return "reverted";
      return "kept";
    }
    return dropped.has(id) ? "cut" : "unused";
  }

  const sources = [
    ...master.experience.map((job) => ({
      id: job.id,
      title: `${job.role}, ${job.org}`,
      subtitle: `${job.start} – ${job.end}`,
      facts: job.bullets,
    })),
    ...master.projects.map((project) => ({
      id: project.id,
      title: project.name,
      subtitle: project.tech.join(", "),
      facts: project.bullets,
    })),
  ];

  const byRank = (id: string) => rank.get(id) ?? Number.MAX_SAFE_INTEGER;

  return sources
    .map((source): DiffEntry => {
      const bullets = source.facts
        .map((fact) => ({
          id: fact.id,
          text: fact.text,
          change: changeOf(fact.id),
          unreadable: unreadable.has(fact.id),
          violations: (report?.violations ?? [])
            .filter((v) => v.factId === fact.id)
            .map((v) => `${v.kind}: ${v.detail}`),
        }))
        .sort(
          (a, b) => BULLET_ORDER[a.change] - BULLET_ORDER[b.change] || byRank(a.id) - byRank(b.id),
        );
      const included = bullets.some((b) => rank.has(b.id));
      return {
        id: source.id,
        title: source.title,
        subtitle: source.subtitle,
        change: included ? "included" : droppedEntries.has(source.id) ? "cut" : "unused",
        bullets,
      };
    })
    .sort(
      (a, b) =>
        ENTRY_ORDER[a.change] - ENTRY_ORDER[b.change] ||
        Math.min(...a.bullets.map((x) => byRank(x.id))) -
          Math.min(...b.bullets.map((x) => byRank(x.id))),
    );
}

export function countChanges(entries: DiffEntry[]) {
  const counts: Record<BulletChange, number> = {
    kept: 0,
    reworded: 0,
    reverted: 0,
    cut: 0,
    unused: 0,
  };
  for (const entry of entries) for (const bullet of entry.bullets) counts[bullet.change] += 1;
  return counts;
}
