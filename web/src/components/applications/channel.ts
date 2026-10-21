import type { ApplicationChannel } from "@/lib/api/types";

const LABELS: Record<ApplicationChannel, string> = {
  ats: "ATS",
  copilot: "Copilot",
  outside: "Applied yourself",
};

export function channelLabel(channel: ApplicationChannel) {
  return LABELS[channel];
}
