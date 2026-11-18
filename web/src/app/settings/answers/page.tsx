import type { Metadata } from "next";

import { PageHeader } from "@/components/page-header";
import { AnswersView } from "@/components/settings/answers-view";

export const metadata: Metadata = { title: "Your answers" };

export default function AnswersPage() {
  return (
    <>
      <PageHeader
        title="Your answers"
        description="Questions application forms keep stopping on. Answer each once and Teky fills it in every time."
      />
      <div className="max-w-3xl">
        <AnswersView />
      </div>
    </>
  );
}
