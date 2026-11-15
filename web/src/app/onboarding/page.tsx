import type { Metadata } from "next";
import { Suspense } from "react";

import { OnboardingWizard } from "@/components/onboarding/onboarding-wizard";
import { PageHeader } from "@/components/page-header";

export const metadata: Metadata = { title: "Set up Teky" };

export default function OnboardingPage() {
  return (
    <>
      <PageHeader
        title="Set up Teky"
        description="A few steps so Teky can find jobs for you and fill in applications."
      />
      <Suspense>
        <OnboardingWizard />
      </Suspense>
    </>
  );
}
