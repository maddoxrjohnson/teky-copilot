"use client";

import { type DragEvent, type FormEvent, useEffect, useId, useState } from "react";

import { ErrorState } from "@/components/error-state";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import { useResumeImportWhileReading, useUploadResume } from "@/lib/queries/onboarding";
import { useMasterResume } from "@/lib/queries/resume";
import { cn } from "@/lib/utils";

import { StepActions } from "./fields";

const MAX_BYTES = 5 * 1024 * 1024;
// Past this, the worker may be down, so the upload control comes back for a retry.
const SLOW_MS = 2 * 60 * 1000;

const UPLOAD_ERRORS: Record<string, string> = {
  too_large: "This file is over 5 MB. Save a smaller PDF and try again.",
  not_pdf: "Teky can’t open this file as a PDF. Export your resume as a PDF and try again.",
  too_long: "This PDF is too long to be a resume. Upload just your resume, 10 pages at most.",
  no_text:
    "This PDF has no text in it, probably a scan. Export it from Word or Google Docs as a PDF and try again.",
};

function uploadMessage(error: Error): string {
  if (error instanceof ApiError) {
    const known = UPLOAD_ERRORS[error.code];
    if (known) return known;
    if (error.status === 503)
      return "Teky can’t read resumes right now. Try again in a few minutes.";
    if (error.status === 409) return error.message;
  }
  return `The upload didn’t work: ${error.message}`;
}

function isPdf(file: File) {
  return file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
}

export function ResumeStep({
  onNext,
  onKeep,
  onUploaded,
}: {
  onNext: () => void;
  /** Skips reviewing when the saved resume should stay as it is. */
  onKeep: () => void;
  onUploaded: () => void;
}) {
  const imported = useResumeImportWhileReading();
  const master = useMasterResume();
  const upload = useUploadResume();
  const [localError, setLocalError] = useState<string | null>(null);
  const [dragging, setDragging] = useState(false);
  const inputId = useId();
  // The upload whose reading has run long, keyed by its time so a new upload starts the clock over.
  const [slowUpload, setSlowUpload] = useState<string | null>(null);
  const readingSince =
    imported.data?.status === "reading" ? (imported.data.uploaded_at ?? "unknown") : null;

  useEffect(() => {
    if (readingSince === null) return;
    const timer = setTimeout(() => setSlowUpload(readingSince), SLOW_MS);
    return () => clearTimeout(timer);
  }, [readingSince]);

  function send(file: File | undefined) {
    if (!file) return;
    upload.reset();
    if (!isPdf(file)) {
      setLocalError(UPLOAD_ERRORS.not_pdf);
      return;
    }
    if (file.size > MAX_BYTES) {
      setLocalError(UPLOAD_ERRORS.too_large);
      return;
    }
    setLocalError(null);
    upload.mutate(file, { onSuccess: onUploaded });
  }

  function drop(event: DragEvent) {
    event.preventDefault();
    setDragging(false);
    send(event.dataTransfer.files[0]);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (imported.data?.status === "ready") onNext();
  }

  if (!imported.data) {
    if (imported.isPending) return <Skeleton className="h-40 w-full" />;
    return (
      <ErrorState
        title="Couldn’t check your resume upload."
        error={imported.error}
        onRetry={imported.refetch}
      />
    );
  }

  const state = imported.data;
  const slow = readingSince !== null && slowUpload === readingSince;
  const reading = upload.isPending || state.status === "reading";
  const canUpload = !upload.isPending && (state.status !== "reading" || slow);
  const error = localError ?? (upload.isError ? uploadMessage(upload.error) : null);

  return (
    <form onSubmit={submit} noValidate className="space-y-4">
      <p className="text-muted-foreground text-sm">
        Upload your resume as a PDF. Teky reads it to fill in the next steps for you. When you
        apply, Teky sends your PDF exactly as it is.
      </p>

      {reading ? (
        <p role="status" className="bg-muted/50 rounded-lg border px-3 py-6 text-center text-sm">
          {upload.isPending ? "Uploading your resume…" : "Reading your resume…"}
          <span className="text-muted-foreground mt-1 block text-xs">
            {canUpload
              ? "This is taking longer than usual. You can keep waiting or upload your PDF again."
              : "This usually takes under a minute."}
          </span>
        </p>
      ) : null}
      {!canUpload ? null : (
        <div
          onDragOver={(event) => {
            event.preventDefault();
            setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={drop}
          className={cn(
            "flex flex-col items-center gap-3 rounded-lg border border-dashed px-4 py-8 text-center",
            dragging && "border-primary bg-muted/50",
          )}
        >
          <p className="text-sm">Drop your resume PDF here, or</p>
          <input
            id={inputId}
            type="file"
            accept=".pdf,application/pdf"
            className="peer sr-only"
            onChange={(event) => {
              send(event.target.files?.[0]);
              // Lets the same file be picked again after an error.
              event.target.value = "";
            }}
          />
          <label
            htmlFor={inputId}
            className="bg-primary text-primary-foreground peer-focus-visible:ring-ring/50 inline-flex h-8 cursor-pointer items-center rounded-lg px-3 text-sm font-medium peer-focus-visible:ring-3"
          >
            Choose a PDF
          </label>
          <p className="text-muted-foreground text-xs">One PDF, up to 5 MB.</p>
        </div>
      )}

      {error ? (
        <p role="alert" className="text-destructive text-sm">
          {error}
        </p>
      ) : null}

      {!reading && state.status === "failed" ? (
        <div role="alert" className="text-destructive space-y-1 text-sm">
          <p>Teky couldn’t read that resume.</p>
          {state.error ? <p>{state.error}</p> : null}
          <p>You can upload it again or try a different PDF.</p>
        </div>
      ) : null}

      {!reading && state.status === "ready" ? (
        <p role="status" className="text-sm">
          Teky has read your resume. Press Next to check what it found.
        </p>
      ) : null}

      <StepActions nextDisabled={state.status !== "ready" || upload.isPending}>
        {master.isSuccess && state.status !== "ready" && !reading ? (
          <Button type="button" variant="outline" onClick={onKeep}>
            Keep my current resume
          </Button>
        ) : null}
      </StepActions>
    </form>
  );
}
