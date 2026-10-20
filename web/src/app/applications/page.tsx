import type { Metadata } from "next";
import { Suspense } from "react";

import { ApplicationsBrowser } from "@/components/applications/applications-browser";
import { PageHeader } from "@/components/page-header";

export const metadata: Metadata = { title: "Applications" };

export default function ApplicationsPage() {
  return (
    <>
      <PageHeader
        title="Applications"
        description="Every application Teky is preparing or has sent."
      />
      <Suspense>
        <ApplicationsBrowser />
      </Suspense>
    </>
  );
}
