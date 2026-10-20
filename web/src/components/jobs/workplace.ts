import type { Job } from "@/lib/api/types";

const labels: Record<Job["workplace"], string | null> = {
  remote: "Remote",
  hybrid: "Hybrid",
  onsite: "On-site",
  unknown: null,
};

export function workplaceLabel(workplace: Job["workplace"]) {
  return labels[workplace];
}

/** "Austin, TX · Hybrid", falling back to whichever half is known. */
export function describeLocation(job: Pick<Job, "location" | "workplace">) {
  const workplace = labels[job.workplace];
  if (job.location && workplace && !job.location.toLowerCase().includes(job.workplace)) {
    return `${job.location} · ${workplace}`;
  }
  return job.location ?? workplace ?? "—";
}
