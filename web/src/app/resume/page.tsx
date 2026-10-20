import type { Metadata } from "next";
import { Suspense } from "react";

import { PageHeader } from "@/components/page-header";
import { MasterResumeView } from "@/components/resume/master-resume-view";

export const metadata: Metadata = { title: "Resume" };

export default function ResumePage() {
  return (
    <>
      <PageHeader
        title="Resume"
        description="Your master resume. Every line is a fact that tailored versions draw from."
      />
      <Suspense>
        <MasterResumeView />
      </Suspense>
    </>
  );
}
