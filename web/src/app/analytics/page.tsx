import type { Metadata } from "next";
import { Suspense } from "react";

import { AnalyticsView } from "@/components/analytics/analytics-view";
import { PageHeader } from "@/components/page-header";

export const metadata: Metadata = { title: "Analytics" };

export default function AnalyticsPage() {
  return (
    <>
      <PageHeader
        title="Analytics"
        description="How the search is going: the funnel, who answers, and how fast."
      />
      {/* The range is counted back from today, so it's worked out per visit. */}
      <Suspense>
        <AnalyticsView />
      </Suspense>
    </>
  );
}
