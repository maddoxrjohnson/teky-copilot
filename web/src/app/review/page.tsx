import type { Metadata } from "next";

import { PageHeader } from "@/components/page-header";
import { ReviewQueue } from "@/components/review/review-queue";

export const metadata: Metadata = { title: "Review queue" };

export default function ReviewPage() {
  return (
    <>
      <PageHeader
        title="Review queue"
        description="Everything waiting on your approval before it leaves the machine. Oldest first."
      />
      <ReviewQueue />
    </>
  );
}
