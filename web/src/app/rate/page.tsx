import type { Metadata } from "next";

import { PageHeader } from "@/components/page-header";
import { RateJobs } from "@/components/rating/rate-jobs";

export const metadata: Metadata = { title: "Rate jobs" };

export default function RatePage() {
  return (
    <>
      <PageHeader
        title="Rate jobs"
        description="Tell Teky whether each job is one you'd want, so the scorer can be checked against you."
      />
      <RateJobs />
    </>
  );
}
