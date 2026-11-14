"use client";

import { type FormEvent, useState } from "react";

import { ErrorState } from "@/components/error-state";
import { Resume } from "@/components/resume/master-resume-view";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import type { MasterResume } from "@/lib/api/types";
import { useSaveMasterResume } from "@/lib/queries/onboarding";
import { useMasterResume, useResumeImport } from "@/lib/queries/resume";

import { FormError, StepActions, TextField } from "./fields";
import { useLoadedOnce } from "./loaded-once";

/**
 * `preferDraft` is set after a fresh upload: its draft is reviewed even when an older resume is
 * saved. Otherwise the saved resume wins, since it already holds any corrections.
 */
export function ReviewStep({
  preferDraft,
  onNext,
  onBack,
}: {
  preferDraft: boolean;
  onNext: () => void;
  onBack: () => void;
}) {
  const imported = useResumeImport();
  const master = useMasterResume();
  // Only a missing resume falls back to the draft; one that failed to load may hold corrections
  // the draft would overwrite.
  const unreadable =
    !preferDraft &&
    !master.data &&
    master.isError &&
    !(master.error instanceof ApiError && master.error.status === 404);
  // Data, not status: a failed background refetch keeps the data and must not swap the source.
  const start = useLoadedOnce(!imported.isPending && !master.isPending && !unreadable, () => {
    const draft = imported.data?.status === "ready" ? imported.data.master : null;
    const useDraft = draft !== null && (preferDraft || !master.data);
    return {
      source: useDraft ? draft : (master.data ?? null),
      warnings: useDraft ? (imported.data?.warnings ?? []) : [],
      reviewedUpload: useDraft ? (imported.data?.uploaded_at ?? null) : null,
    };
  });

  if (!start && unreadable) {
    return (
      <ErrorState
        title="Couldn’t load your saved resume."
        error={master.error}
        onRetry={master.refetch}
      />
    );
  }
  if (!start) return <Skeleton className="h-60 w-full" />;
  if (!start.source) {
    return (
      <div className="space-y-4">
        <p className="text-sm">
          There’s no resume to check yet. Go back and upload your resume as a PDF.
        </p>
        <Button type="button" variant="outline" onClick={onBack}>
          Back
        </Button>
      </div>
    );
  }

  return (
    <ReviewForm
      initial={start.source}
      warnings={start.warnings}
      reviewedUpload={start.reviewedUpload}
      onNext={onNext}
      onBack={onBack}
    />
  );
}

type Errors = Record<string, string>;

const REQUIRED = "Fill this in.";

function check(resume: MasterResume): Errors {
  const errors: Errors = {};
  if (!resume.contact.name.trim()) errors["contact.name"] = REQUIRED;
  if (!resume.contact.email.trim()) errors["contact.email"] = REQUIRED;
  resume.experience.forEach((job, i) => {
    for (const key of ["org", "role", "start", "end"] as const) {
      if (!job[key].trim()) errors[`experience.${i}.${key}`] = REQUIRED;
    }
  });
  resume.education.forEach((school, i) => {
    for (const key of ["school", "degree", "end"] as const) {
      if (!school[key].trim()) errors[`education.${i}.${key}`] = REQUIRED;
    }
  });
  return errors;
}

function blankToNull(text: string | null | undefined) {
  const trimmed = text?.trim() ?? "";
  return trimmed ? trimmed : null;
}

function ReviewForm({
  initial,
  warnings,
  reviewedUpload,
  onNext,
  onBack,
}: {
  initial: MasterResume;
  warnings: string[];
  reviewedUpload: string | null;
  onNext: () => void;
  onBack: () => void;
}) {
  const [resume, setResume] = useState(initial);
  const [errors, setErrors] = useState<Errors>({});
  const save = useSaveMasterResume();
  const { contact } = resume;

  function setContact(patch: Partial<MasterResume["contact"]>) {
    setResume((current) => ({ ...current, contact: { ...current.contact, ...patch } }));
  }

  function setJob(index: number, patch: Partial<MasterResume["experience"][number]>) {
    setResume((current) => ({
      ...current,
      experience: current.experience.map((job, i) => (i === index ? { ...job, ...patch } : job)),
    }));
  }

  function setSchool(index: number, patch: Partial<MasterResume["education"][number]>) {
    setResume((current) => ({
      ...current,
      education: current.education.map((school, i) =>
        i === index ? { ...school, ...patch } : school,
      ),
    }));
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const found = check(resume);
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    const body: MasterResume = {
      ...resume,
      contact: {
        ...contact,
        name: contact.name.trim(),
        email: contact.email.trim(),
        phone: blankToNull(contact.phone),
        location: blankToNull(contact.location),
      },
      experience: resume.experience.map((job) => ({
        ...job,
        org: job.org.trim(),
        role: job.role.trim(),
        start: job.start.trim(),
        end: job.end.trim(),
      })),
      education: resume.education.map((school) => ({
        ...school,
        school: school.school.trim(),
        degree: school.degree.trim(),
        end: school.end.trim(),
      })),
    };
    save.mutate({ body, reviewedUpload }, { onSuccess: onNext });
  }

  return (
    <form onSubmit={submit} noValidate className="space-y-6">
      <p className="text-muted-foreground text-sm">
        Check the details Teky uses to match you with jobs, and fix anything it got wrong. Teky
        sends your PDF exactly as it is, so the wording here is only used to find jobs that fit.
      </p>

      {warnings.length > 0 ? (
        <section
          aria-label="Things to check"
          className="bg-muted/50 rounded-lg border px-3 py-2 text-sm"
        >
          <p className="font-medium">Things to check</p>
          <ul className="mt-1 list-disc space-y-1 pl-5">
            {warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </section>
      ) : null}

      <fieldset className="space-y-3">
        <legend className="mb-2 font-medium">Contact</legend>
        <div className="grid gap-3 sm:grid-cols-2">
          <TextField
            label="Name"
            value={contact.name}
            onChange={(name) => setContact({ name })}
            error={errors["contact.name"]}
            required
          />
          <TextField
            label="Email"
            type="email"
            value={contact.email}
            onChange={(email) => setContact({ email })}
            error={errors["contact.email"]}
            required
          />
          <TextField
            label="Phone"
            type="tel"
            value={contact.phone ?? ""}
            onChange={(phone) => setContact({ phone })}
          />
          <TextField
            label="Location"
            value={contact.location ?? ""}
            onChange={(location) => setContact({ location })}
          />
        </div>
      </fieldset>

      {resume.experience.map((job, i) => (
        <fieldset key={job.id} className="space-y-3">
          <legend className="mb-2 font-medium">Job {i + 1}</legend>
          <div className="grid gap-3 sm:grid-cols-2">
            <TextField
              label="Organization"
              value={job.org}
              onChange={(org) => setJob(i, { org })}
              error={errors[`experience.${i}.org`]}
              required
            />
            <TextField
              label="Role"
              value={job.role}
              onChange={(role) => setJob(i, { role })}
              error={errors[`experience.${i}.role`]}
              required
            />
            <TextField
              label="Start"
              hint="For example, May 2021"
              value={job.start}
              onChange={(start) => setJob(i, { start })}
              error={errors[`experience.${i}.start`]}
              required
            />
            <TextField
              label="End"
              hint="For example, Aug 2023, or Present"
              value={job.end}
              onChange={(end) => setJob(i, { end })}
              error={errors[`experience.${i}.end`]}
              required
            />
          </div>
        </fieldset>
      ))}

      {resume.education.map((school, i) => (
        <fieldset key={`school-${i}`} className="space-y-3">
          <legend className="mb-2 font-medium">School {i + 1}</legend>
          <div className="grid gap-3 sm:grid-cols-3">
            <TextField
              label="School"
              value={school.school}
              onChange={(name) => setSchool(i, { school: name })}
              error={errors[`education.${i}.school`]}
              required
            />
            <TextField
              label="Degree"
              value={school.degree}
              onChange={(degree) => setSchool(i, { degree })}
              error={errors[`education.${i}.degree`]}
              required
            />
            <TextField
              label="End"
              hint="For example, May 2015"
              value={school.end}
              onChange={(end) => setSchool(i, { end })}
              error={errors[`education.${i}.end`]}
              required
            />
          </div>
        </fieldset>
      ))}

      <section aria-label="What Teky read" className="space-y-2">
        <h3 className="font-medium">What Teky read</h3>
        <p className="text-muted-foreground text-sm">
          The lines under each job can’t be changed here. They only help Teky match jobs.
        </p>
        <Resume resume={resume} />
      </section>

      {Object.keys(errors).length > 0 ? (
        <p role="alert" className="text-destructive text-sm">
          Some details are missing. Fill in the boxes marked above.
        </p>
      ) : null}
      <FormError error={save.error} />
      <StepActions onBack={onBack} pending={save.isPending} />
    </form>
  );
}
