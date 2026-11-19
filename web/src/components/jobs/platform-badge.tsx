import { Badge } from "@/components/ui/badge";
import type { AtsProvider, Job, JobSource } from "@/lib/api/types";

type Platform = JobSource | AtsProvider;

const labels: Record<Platform, string> = {
  linkedin: "LinkedIn",
  handshake: "Handshake",
  indeed: "Indeed",
  hiringcafe: "hiring.cafe",
  greenhouse: "Greenhouse",
  lever: "Lever",
  ashby: "Ashby",
  workday: "Workday",
  smartrecruiters: "SmartRecruiters",
  manual: "Manual",
  adzuna: "Adzuna",
  aggregator: "Job list",
  other: "Other ATS",
  icims: "iCIMS",
  successfactors: "SuccessFactors",
  taleo: "Taleo",
  oracle: "Oracle",
};

export function platformLabel(platform: Platform) {
  return labels[platform];
}

export function isPlatform(key: string): key is Platform {
  return Object.hasOwn(labels, key);
}

export function PlatformBadge({ platform }: { platform: Platform }) {
  return <Badge variant="outline">{labels[platform]}</Badge>;
}

/** Every board the job was seen on, then its ATS if that isn't one of them. */
export function JobPlatforms({ job }: { job: Pick<Job, "platforms" | "ats_provider"> }) {
  const platforms = [
    ...new Set<Platform>([...job.platforms, ...(job.ats_provider ? [job.ats_provider] : [])]),
  ];
  if (!platforms.length) return <>—</>;
  return (
    <span className="flex flex-wrap gap-1">
      {platforms.map((platform) => (
        <PlatformBadge key={platform} platform={platform} />
      ))}
    </span>
  );
}
