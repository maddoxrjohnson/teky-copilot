import type { Metadata } from "next";
import { Suspense } from "react";

import { JobDetailView } from "@/components/jobs/job-detail";

export const metadata: Metadata = { title: "Job" };
// The shell reads the pathname, which for an unlisted job id only exists at request time.
export const instant = false;

export default function JobPage({ params }: PageProps<"/jobs/[id]">) {
  return (
    <Suspense>
      <JobDetail params={params} />
    </Suspense>
  );
}

async function JobDetail({ params }: Pick<PageProps<"/jobs/[id]">, "params">) {
  const { id } = await params;
  return <JobDetailView id={id} />;
}
