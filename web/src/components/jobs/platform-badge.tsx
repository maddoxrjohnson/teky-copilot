import { Badge } from "@/components/ui/badge";
import type { components } from "@/lib/api/schema";
import type { Job } from "@/lib/api/types";

type Platform = components["schemas"]["JobSource"] | components["schemas"]["AtsProvider"];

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
  other: "Other ATS",
};

export function platformLabel(platform: Platform) {
  return labels[platform];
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
