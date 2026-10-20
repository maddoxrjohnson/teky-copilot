"use client";

import { ExternalLinkIcon, FileTextIcon } from "lucide-react";
import { useId, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type { Job } from "@/lib/api/types";
import { useSetJobDescription } from "@/lib/queries/jobs";

import { FitScore } from "./fit-score";

// Mirrors DESCRIPTION_MIN_CHARS and DESCRIPTION_MAX_CHARS in backend/src/teky/domain/jobs.py.
export const DESCRIPTION_MIN = 200;
export const DESCRIPTION_MAX = 30_000;

/** Scored from an alert's title, company and location, with nothing yet to tailor against. */
export function needsDescription(job: Job) {
  return job.fit_provisional && !job.has_description && !job.closed_at;
}

export function AddDescriptionForm({ job, onSaved }: { job: Job; onSaved?: () => void }) {
  const save = useSetJobDescription(job.id);
  const [text, setText] = useState("");
  const id = useId();
  const length = text.trim().length;
  const short = length < DESCRIPTION_MIN;

  return (
    <form
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        if (short) return;
        save.mutate(
          { text, source: "pasted" },
          {
            onSuccess: () => {
              toast.success("Description saved", {
                description: "Teky rescores the job with it, then applies if it fits.",
              });
              setText("");
              onSaved?.();
            },
            onError: (error) =>
              toast.error("Could not save the description", { description: error.message }),
          },
        );
      }}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
        <div className="flex items-center gap-2">
          <span className="text-muted-foreground">Provisional fit</span>
          <FitScore score={job.fit_score} />
        </div>
        {/* A plain link: the user opens the listing; Teky never fetches the board itself. */}
        <a
          href={job.apply_url}
          target="_blank"
          rel="noreferrer"
          className="inline-flex items-center gap-1 font-medium underline underline-offset-3"
        >
          Open listing
          <ExternalLinkIcon aria-hidden className="size-3.5" />
          <span className="sr-only">(opens in a new tab)</span>
        </a>
      </div>
      <div className="grid gap-1.5">
        <Label htmlFor={id}>Job description</Label>
        <Textarea
          id={id}
          value={text}
          onChange={(event) => setText(event.target.value)}
          placeholder="Copy the description from the listing and paste it here."
          maxLength={DESCRIPTION_MAX}
          className="max-h-80 min-h-40"
          aria-describedby={`${id}-count`}
        />
        <p id={`${id}-count`} className="text-muted-foreground text-xs">
          {short
            ? `${length}/${DESCRIPTION_MIN} characters at least`
            : `${length.toLocaleString()} characters`}
        </p>
      </div>
      <Button type="submit" disabled={short || save.isPending}>
        <FileTextIcon aria-hidden />
        {save.isPending ? "Saving…" : "Save description"}
      </Button>
    </form>
  );
}

export function AddDescriptionDialog({ job }: { job: Job }) {
  const [open, setOpen] = useState(false);

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline">
          Add description
        </Button>
      </DialogTrigger>
      <DialogContent className="sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Add a description for {job.title}</DialogTitle>
          <DialogDescription>
            The alert only named this job, so its score is a guess from the title. Paste the
            description from the listing, or send it with the Teky extension, and Teky rescores it.
          </DialogDescription>
        </DialogHeader>
        <AddDescriptionForm job={job} onSaved={() => setOpen(false)} />
      </DialogContent>
    </Dialog>
  );
}
