import type { DroppedBullet, RoleAnswer } from "@/lib/api/types";

export type Decision = "undecided" | "keep" | "drop";
export type Proposal = { text: string; decision: Decision };

export type RoleProgress = {
  answers: RoleAnswer[];
  // The last follow-up round came back empty.
  nothingMore: boolean;
  proposals: Proposal[] | null;
  dropped: DroppedBullet[];
};

export type BuildProgress = { current: string | null; roles: Record<string, RoleProgress> };

export const emptyRole: RoleProgress = {
  answers: [],
  nothingMore: false,
  proposals: null,
  dropped: [],
};

const KEY = "teky.resume-build.v1";

const isString = (value: unknown): value is string => typeof value === "string";
const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

function listOf<T>(value: unknown, item: (raw: Record<string, unknown>) => T | null): T[] | null {
  if (!Array.isArray(value)) return null;
  const items = value.map((raw) => (isRecord(raw) ? item(raw) : null));
  return items.every((parsed) => parsed !== null) ? (items as T[]) : null;
}

function parseRole(raw: unknown): RoleProgress | null {
  if (!isRecord(raw)) return null;
  const answers = listOf(raw.answers, ({ question, answer }) =>
    isString(question) && isString(answer) ? { question, answer } : null,
  );
  const dropped = listOf(raw.dropped, ({ text, reason }) =>
    isString(text) && isString(reason) ? { text, reason } : null,
  );
  const proposals =
    raw.proposals === null
      ? null
      : listOf(raw.proposals, ({ text, decision }) =>
          isString(text) && (decision === "undecided" || decision === "keep" || decision === "drop")
            ? { text, decision: decision as Decision }
            : null,
        );
  if (!answers || !dropped || (raw.proposals !== null && !proposals)) return null;
  return { answers, nothingMore: raw.nothingMore === true, proposals, dropped };
}

function parseProgress(text: string | null): BuildProgress {
  const progress: BuildProgress = { current: null, roles: {} };
  try {
    const raw: unknown = JSON.parse(text ?? "null");
    if (!isRecord(raw)) return progress;
    if (isString(raw.current)) progress.current = raw.current;
    if (isRecord(raw.roles)) {
      for (const [id, value] of Object.entries(raw.roles)) {
        const role = parseRole(value);
        if (role) progress.roles[id] = role;
      }
    }
  } catch {
    // Junk in storage: start fresh.
  }
  return progress;
}

// Kept outside React so a request that finishes after the page is left still lands here.
const EMPTY: BuildProgress = { current: null, roles: {} };
let memory: string | null = null;
let memoryOnly = false;
let cache: { text: string | null; progress: BuildProgress } = { text: null, progress: EMPTY };
const listeners = new Set<() => void>();

function readText() {
  if (memoryOnly) return memory;
  try {
    return window.localStorage.getItem(KEY);
  } catch {
    // No storage (private window, blocked site data): progress lasts this visit only.
    memoryOnly = true;
    return memory;
  }
}

export function getProgress(): BuildProgress {
  const text = readText();
  if (text !== cache.text) cache = { text, progress: parseProgress(text) };
  return cache.progress;
}

export const getServerProgress = () => EMPTY;

export function subscribeProgress(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function setProgress(change: (progress: BuildProgress) => BuildProgress) {
  const text = JSON.stringify(change(getProgress()));
  memory = text;
  if (!memoryOnly) {
    try {
      window.localStorage.setItem(KEY, text);
    } catch {
      memoryOnly = true;
    }
  }
  for (const listener of listeners) listener();
}

/** For tests: forget a broken storage seen by an earlier test. */
export function resetProgressStore() {
  memory = null;
  memoryOnly = false;
  cache = { text: null, progress: EMPTY };
}

export function setCurrentRole(roleId: string) {
  setProgress((progress) => ({ ...progress, current: roleId }));
}

export function updateRole(roleId: string, change: (role: RoleProgress) => RoleProgress | null) {
  setProgress((progress) => {
    const roles = { ...progress.roles };
    const changed = change(roles[roleId] ?? emptyRole);
    if (changed) roles[roleId] = changed;
    else delete roles[roleId];
    return { ...progress, roles };
  });
}

const onRole = (bullets: { text: string }[]) => new Set(bullets.map((fact) => fact.text.trim()));

/**
 * Drops jobs no longer on the resume and drafts already added to their job, then opens the job
 * asked for (or the last one open, or the first).
 */
export function openProgress(
  roles: { id: string; bullets: { text: string }[] }[],
  asked: string | null,
) {
  setProgress((progress) => {
    const ids = roles.map((role) => role.id);
    const kept: Record<string, RoleProgress> = {};
    for (const role of roles) {
      const saved = progress.roles[role.id];
      if (!saved) continue;
      const there = onRole(role.bullets);
      kept[role.id] = {
        ...saved,
        proposals:
          saved.proposals && saved.proposals.filter((proposal) => !there.has(proposal.text.trim())),
      };
    }
    const current =
      asked && ids.includes(asked)
        ? asked
        : progress.current && ids.includes(progress.current)
          ? progress.current
          : ids[0];
    return { current, roles: kept };
  });
}

/** After a save, forgets each job whose kept drafts are now all on it. */
export function forgetAdded(saved: { experience: { id: string; bullets: { text: string }[] }[] }) {
  setProgress((progress) => {
    const roles = { ...progress.roles };
    for (const role of saved.experience) {
      const kept = (roles[role.id]?.proposals ?? [])
        .filter((proposal) => proposal.decision === "keep")
        .map((proposal) => proposal.text.trim())
        .filter(Boolean);
      const there = onRole(role.bullets);
      if (kept.length > 0 && kept.every((text) => there.has(text))) delete roles[role.id];
    }
    return { ...progress, roles };
  });
}
