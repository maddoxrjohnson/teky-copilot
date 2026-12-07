"use client";

import { type FormEvent, useId, useState } from "react";

import { ErrorState } from "@/components/error-state";
import {
  browserZone,
  DEFAULT_PREFERENCES,
  toList,
  toTitles,
} from "@/components/settings/preferences-form";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api/client";
import type { Preferences } from "@/lib/api/types";
import { useSaveOnboardingPreferences } from "@/lib/queries/onboarding";
import { usePreferences } from "@/lib/queries/settings";

import { FieldError, FormError, StepActions } from "./fields";
import { useLoadedOnce } from "./loaded-once";

export function PreferencesStep({ onNext, onBack }: { onNext: () => void; onBack: () => void }) {
  const preferences = usePreferences();
  const code = preferences.error instanceof ApiError ? preferences.error.code : null;
  // A saved file that won't load is replaced, as when there is none; other errors can be retried.
  const failed =
    !preferences.data &&
    preferences.isError &&
    code !== "preferences_missing" &&
    code !== "preferences_invalid";
  const start = useLoadedOnce(!preferences.isPending && !failed, () => ({
    existing: preferences.data ?? null,
    unreadable: !preferences.data && code === "preferences_invalid",
  }));

  if (start) {
    return (
      <PreferencesStepForm
        existing={start.existing}
        unreadable={start.unreadable}
        onNext={onNext}
        onBack={onBack}
      />
    );
  }
  if (failed) {
    return (
      <ErrorState
        title="Couldn’t load your search."
        error={preferences.error}
        onRetry={preferences.refetch}
      />
    );
  }
  return <Skeleton className="h-60 w-full" />;
}

function PreferencesStepForm({
  existing,
  unreadable,
  onNext,
  onBack,
}: {
  existing: Preferences | null;
  unreadable: boolean;
  onNext: () => void;
  onBack: () => void;
}) {
  const base = existing ?? DEFAULT_PREFERENCES;
  const [titles, setTitles] = useState(base.titles.join("\n"));
  const [locations, setLocations] = useState(base.locations.join("\n"));
  const [remoteOk, setRemoteOk] = useState(base.remote_ok);
  const [titlesError, setTitlesError] = useState<string | undefined>();
  const save = useSaveOnboardingPreferences();
  const ids = useId();

  function submit(event: FormEvent) {
    event.preventDefault();
    const list = toTitles(titles);
    if (list.length === 0) {
      setTitlesError("Add at least one job title.");
      return;
    }
    setTitlesError(undefined);
    save.mutate(
      {
        ...base,
        titles: list,
        locations: toList(locations),
        remote_ok: remoteOk,
        // Fresh start only: send the uploaded PDF as it is, find jobs without reading alert
        // emails. A saved search keeps what it already chose.
        ...(existing
          ? {}
          : {
              resume_mode: "as_is" as const,
              discovery: { ...base.discovery, alert_emails: false },
              timezone: browserZone(),
            }),
      },
      { onSuccess: onNext },
    );
  }

  return (
    <form onSubmit={submit} noValidate className="space-y-4">
      <p className="text-muted-foreground text-sm">
        Tell Teky what jobs to look for. Put each one on its own line.
      </p>
      {unreadable ? (
        <p role="note" className="bg-muted/50 rounded-lg border px-3 py-2 text-sm">
          Teky couldn’t read your saved search, so this starts fresh. Saving replaces your saved
          search settings with these.
        </p>
      ) : null}

      <div className="space-y-1.5">
        <Label htmlFor={`${ids}-titles`}>Job titles</Label>
        <Textarea
          id={`${ids}-titles`}
          value={titles}
          onChange={(event) => setTitles(event.target.value)}
          aria-invalid={titlesError ? true : undefined}
          aria-describedby={`${ids}-titles-hint${titlesError ? ` ${ids}-titles-error` : ""}`}
        />
        <p id={`${ids}-titles-hint`} className="text-muted-foreground text-xs">
          One per line or separated by commas, like Business Analyst. Add at least one.
        </p>
        <FieldError id={`${ids}-titles-error`}>{titlesError}</FieldError>
      </div>

      <div className="space-y-1.5">
        <Label htmlFor={`${ids}-locations`}>Locations</Label>
        <Textarea
          id={`${ids}-locations`}
          value={locations}
          onChange={(event) => setLocations(event.target.value)}
          aria-describedby={`${ids}-locations-hint`}
        />
        <p id={`${ids}-locations-hint`} className="text-muted-foreground text-xs">
          Cities you’d work in, one per line, like Chicago, IL. Leave blank to look anywhere.
        </p>
      </div>

      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={remoteOk}
          onChange={(event) => setRemoteOk(event.target.checked)}
          className="accent-primary size-4"
        />
        Open to remote jobs
      </label>

      <FormError error={save.error} />
      <StepActions onBack={onBack} pending={save.isPending} />
    </form>
  );
}
