"use client";

import { useState } from "react";

import { ResumeBuilder } from "@/components/resume/resume-builder";

import { SkipActions } from "./fields";

export function RolesStep({ onNext, onBack }: { onNext: () => void; onBack: () => void }) {
  const [added, setAdded] = useState(false);
  return (
    <div className="space-y-4">
      <p className="text-sm">
        Optional: answer a few questions about each job and Teky drafts new bullets from your
        answers. More detail gives Teky more to tailor each resume from. You can also do this later
        from your resume.
      </p>
      <ResumeBuilder roleInUrl={false} onAdded={() => setAdded(true)} />
      <SkipActions done={added} onBack={onBack} onNext={onNext} />
    </div>
  );
}
