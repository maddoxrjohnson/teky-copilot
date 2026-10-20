import type { Metadata } from "next";
import { Suspense } from "react";

import { JobsBrowser } from "@/components/jobs/jobs-browser";
import { PageHeader } from "@/components/page-header";

export const metadata: Metadata = { title: "Jobs" };

export default function JobsPage() {
  return (
    <>
      <PageHeader title="Jobs" description="Postings discovered and scored against your resume." />
      <Suspense>
        <JobsBrowser />
      </Suspense>
    </>
  );
}
