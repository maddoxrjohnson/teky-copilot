import type { Metadata } from "next";

import { PageHeader } from "@/components/page-header";
import { QuestionsView } from "@/components/questions/questions-view";

export const metadata: Metadata = { title: "Open questions" };

export default function QuestionsPage() {
  return (
    <>
      <PageHeader
        title="Open questions"
        description="Questions your waiting applications still need answered. Answer one once and Teky fills it on every form that asks it."
      />
      <div className="max-w-3xl">
        <QuestionsView />
      </div>
    </>
  );
}
