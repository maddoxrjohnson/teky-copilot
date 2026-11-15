import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { PageHeader } from "@/components/page-header";
import { ResumeBuilder } from "@/components/resume/resume-builder";
import { Button } from "@/components/ui/button";

export const metadata: Metadata = { title: "Add detail to your resume" };

export default function ResumeBuildPage() {
  return (
    <>
      <PageHeader
        title="Add detail to your resume"
        description="Answer a few questions about each job and Teky drafts new bullets from your answers."
        actions={
          <Button variant="ghost" size="sm" asChild>
            <Link href="/resume">Back to your resume</Link>
          </Button>
        }
      />
      <Suspense>
        <ResumeBuilder />
      </Suspense>
    </>
  );
}
