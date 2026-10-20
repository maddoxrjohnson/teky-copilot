import type { Metadata } from "next";
import { Suspense } from "react";

import { OutreachBrowser } from "@/components/outreach/outreach-browser";
import { PageHeader } from "@/components/page-header";

export const metadata: Metadata = { title: "Outreach" };

export default function OutreachPage() {
  return (
    <>
      <PageHeader title="Outreach" description="Drafted messages to recruiters and contacts." />
      <Suspense>
        <OutreachBrowser />
      </Suspense>
    </>
  );
}
