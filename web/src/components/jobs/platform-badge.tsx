import { Badge } from "@/components/ui/badge";
import type { components } from "@/lib/api/schema";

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
