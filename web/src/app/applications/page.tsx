import type { Metadata } from "next";
import { Suspense } from "react";

import { ApplicationsBrowser } from "@/components/applications/applications-browser";
import { CopilotQueue } from "@/components/applications/copilot-queue";
import { PageHeader } from "@/components/page-header";

export const metadata: Metadata = { title: "Applications" };

export default function ApplicationsPage() {
  return (
    <>
      <PageHeader
        title="Applications"
        description="Every application Teky is preparing or has sent."
      />
      <div className="space-y-6">
        <CopilotQueue />
        <Suspense>
          <ApplicationsBrowser />
        </Suspense>
      </div>
    </>
  );
}
