import type { Fact, MasterResume } from "@/lib/api/types";

function usedIds(master: MasterResume) {
  const ids = new Set<string>();
  for (const entry of [...master.experience, ...master.projects]) {
    ids.add(entry.id);
    for (const fact of entry.bullets) ids.add(fact.id);
  }
  for (const school of master.education) for (const fact of school.coursework) ids.add(fact.id);
  for (const facts of Object.values(master.extras)) for (const fact of facts) ids.add(fact.id);
  return ids;
}

/** The master with these bullets added to the job, or null when the job isn't in it any more. */
export function addBullets(
  master: MasterResume,
  roleId: string,
  texts: string[],
): MasterResume | null {
  if (!master.experience.some((entry) => entry.id === roleId)) return null;
  // Numbered after the highest one so a removed bullet's id isn't reused; still skipping any id
  // taken elsewhere, since the backend rejects a master with a repeated id.
  const used = usedIds(master);
  const prefix = `${roleId}-`;
  let highest = 0;
  for (const id of used) {
    const suffix = id.startsWith(prefix) ? id.slice(prefix.length) : "";
    if (/^\d+$/.test(suffix)) highest = Math.max(highest, Number(suffix));
  }
  const added: Fact[] = [];
  for (let n = highest + 1; added.length < texts.length; n++) {
    const id = `${roleId}-${n}`;
    if (used.has(id)) continue;
    added.push({ id, text: texts[added.length], tags: [] });
  }
  return {
    ...master,
    experience: master.experience.map((entry) =>
      entry.id === roleId ? { ...entry, bullets: [...entry.bullets, ...added] } : entry,
    ),
  };
}

/**
 * The master with one job or project bullet given new text (null removes it), or null when the
 * bullet isn't in it any more.
 */
export function changeBullet(
  master: MasterResume,
  factId: string,
  text: string | null,
): MasterResume | null {
  let found = false;
  const change = (bullets: Fact[]) =>
    bullets.flatMap((fact) => {
      if (fact.id !== factId) return [fact];
      found = true;
      return text === null ? [] : [{ ...fact, text }];
    });
  const changed = {
    ...master,
    experience: master.experience.map((entry) => ({ ...entry, bullets: change(entry.bullets) })),
    projects: master.projects.map((project) => ({ ...project, bullets: change(project.bullets) })),
  };
  return found ? changed : null;
}

export type TailoringReadiness =
  { ok: true } | { ok: false; reason: string; roleId: string | null };

/** Whether the master has enough in it to tailor from: a job, and at least 2 lines for each. */
export function tailoringReadiness(master: MasterResume): TailoringReadiness {
  if (master.experience.length === 0) {
    return {
      ok: false,
      reason: "Your master resume has no jobs, so Teky can’t tailor from it yet",
      roleId: null,
    };
  }
  const short = master.experience.find((entry) => entry.bullets.length < 2);
  if (short) {
    const job = [short.role, short.org].filter(Boolean).join(" at ");
    return { ok: false, reason: `Add at least 2 lines to ${job} first`, roleId: short.id };
  }
  return { ok: true };
}
