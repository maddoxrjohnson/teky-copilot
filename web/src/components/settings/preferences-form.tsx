"use client";

import { type FormEvent, useId, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { NativeSelect } from "@/components/ui/native-select";
import { Textarea } from "@/components/ui/textarea";
import type { Preferences } from "@/lib/api/types";
import { useSavePreferences } from "@/lib/queries/settings";

/** What the backend's Preferences model fills in for anything left out. */
export const DEFAULT_PREFERENCES: Preferences = {
  titles: [],
  keywords: [],
  excluded_keywords: { title: [], anywhere: [] },
  locations: [],
  remote_ok: true,
  travel_ok: null,
  part_time_ok: false,
  min_fit_score: 0.6,
  daily_caps: { applications_per_day: 10, outreach_per_day: 5 },
  outreach: {
    work_start_hour: 9,
    work_end_hour: 17,
    follow_up_after_business_days: 5,
    connection_note_chars: 200,
    auto_suggest: true,
  },
  discovery: { companies: [], poll_boards: true, alert_emails: true, feeds: [], company_lists: [] },
  timezone: "UTC",
  resume_mode: "tailored",
  fill_essay_drafts: false,
  tick_terms_boxes: false,
};

function knownZones(): string[] {
  try {
    return Intl.supportedValuesOf("timeZone");
  } catch {
    return [];
  }
}

export function browserZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone;
  } catch {
    return "UTC";
  }
}

// Titles split on commas too: people list them on one line, and a search title rarely holds one.
// Locations can't ("Chicago, IL").
export function toTitles(text: string): string[] {
  return toList(text, /[\n,]/);
}

/** One entry per line: trimmed, blank lines and repeats dropped. */
export function toList(text: string, separator: RegExp = /\n/): string[] {
  return [
    ...new Set(
      text
        .split(separator)
        .map((line) => line.trim())
        .filter(Boolean),
    ),
  ];
}

function wholeNumber(text: string): number | null {
  if (!/^\d+$/.test(text.trim())) return null;
  return Number(text);
}

const TRAVEL_CHOICES = { unset: null, fine: true, no: false } as const;
type TravelChoice = keyof typeof TRAVEL_CHOICES;

function travelChoice(travelOk: boolean | null | undefined): TravelChoice {
  if (travelOk === true) return "fine";
  return travelOk === false ? "no" : "unset";
}

type Errors = Partial<Record<"titles" | "minFit" | "applications" | "outreach", string>>;

/**
 * `initial` is the saved preferences, or null when there is no file yet. Saving sends the whole
 * object with only the edited fields replaced, so what this form doesn't show round-trips.
 */
export function PreferencesForm({
  initial,
  onCancel,
  onSaved,
}: {
  initial: Preferences | null;
  onCancel?: () => void;
  onSaved?: () => void;
}) {
  const base = initial ?? DEFAULT_PREFERENCES;
  const save = useSavePreferences();
  const ids = useId();

  const zones = useMemo(() => {
    const list = knownZones();
    const wanted = initial?.timezone ?? (list.includes(browserZone()) ? browserZone() : "UTC");
    const extra = [wanted, "UTC"].filter(
      (zone, i, all) => !list.includes(zone) && all.indexOf(zone) === i,
    );
    return { list: [...extra, ...list], initial: wanted };
  }, [initial?.timezone]);

  const [titles, setTitles] = useState(base.titles.join("\n"));
  const [keywords, setKeywords] = useState(base.keywords.join("\n"));
  const [excludedTitle, setExcludedTitle] = useState(base.excluded_keywords.title.join("\n"));
  const [excludedAnywhere, setExcludedAnywhere] = useState(
    base.excluded_keywords.anywhere.join("\n"),
  );
  const [locations, setLocations] = useState(base.locations.join("\n"));
  const [remoteOk, setRemoteOk] = useState(base.remote_ok);
  const [travel, setTravel] = useState<TravelChoice>(travelChoice(base.travel_ok));
  const [minFit, setMinFit] = useState(String(Math.round(base.min_fit_score * 100)));
  const [applications, setApplications] = useState(String(base.daily_caps.applications_per_day));
  const [outreach, setOutreach] = useState(String(base.daily_caps.outreach_per_day));
  const [timezone, setTimezone] = useState(zones.initial);
  const [alertEmails, setAlertEmails] = useState(base.discovery.alert_emails);
  const [errors, setErrors] = useState<Errors>({});

  function submit(event: FormEvent) {
    event.preventDefault();
    const found: Errors = {};
    const fit = wholeNumber(minFit);
    const apps = wholeNumber(applications);
    const mail = wholeNumber(outreach);
    if (toTitles(titles).length === 0) found.titles = "Add at least one job title.";
    if (fit === null || fit > 100) found.minFit = "Use a whole number from 0 to 100.";
    if (apps === null) found.applications = "Use a whole number, 0 or more.";
    if (mail === null) found.outreach = "Use a whole number, 0 or more.";
    setErrors(found);
    if (Object.keys(found).length > 0 || fit === null || apps === null || mail === null) return;
    // 0.655 shows as 66%; keep it unless the person changed the number.
    const untouchedFit = minFit === String(Math.round(base.min_fit_score * 100));

    save.mutate(
      {
        ...base,
        titles: toTitles(titles),
        keywords: toList(keywords),
        excluded_keywords: { title: toList(excludedTitle), anywhere: toList(excludedAnywhere) },
        locations: toList(locations),
        remote_ok: remoteOk,
        travel_ok: TRAVEL_CHOICES[travel],
        min_fit_score: untouchedFit ? base.min_fit_score : fit / 100,
        daily_caps: { applications_per_day: apps, outreach_per_day: mail },
        discovery: { ...base.discovery, alert_emails: alertEmails },
        timezone,
      },
      { onSuccess: onSaved },
    );
  }

  return (
    <form onSubmit={submit} noValidate className="space-y-4">
      {initial ? null : (
        <p className="text-muted-foreground text-sm">
          Teky needs at least one job title to start looking.
        </p>
      )}
      <p id={`${ids}-lines-hint`} className="text-muted-foreground text-xs">
        Put each entry on its own line; titles can also be split by commas.
      </p>

      <ListField
        hintId={`${ids}-lines-hint`}
        label="Titles"
        value={titles}
        onChange={setTitles}
        error={errors.titles}
        placeholder="Backend Engineer"
      />
      <ListField
        hintId={`${ids}-lines-hint`}
        label="Keywords"
        value={keywords}
        onChange={setKeywords}
      />
      <ListField
        hintId={`${ids}-lines-hint`}
        label="Excluded in titles"
        value={excludedTitle}
        onChange={setExcludedTitle}
      />
      <ListField
        hintId={`${ids}-lines-hint`}
        label="Excluded anywhere"
        value={excludedAnywhere}
        onChange={setExcludedAnywhere}
      />
      <ListField
        hintId={`${ids}-lines-hint`}
        label="Locations"
        value={locations}
        onChange={setLocations}
      />

      <label className="flex items-center gap-2 text-sm">
        <input
          type="checkbox"
          checked={remoteOk}
          onChange={(event) => setRemoteOk(event.target.checked)}
          className="accent-primary size-4"
        />
        Remote jobs are welcome
      </label>

      <div className="space-y-1.5">
        <Label htmlFor={`${ids}-travel`}>Travel for work</Label>
        <NativeSelect
          id={`${ids}-travel`}
          value={travel}
          onChange={(event) => setTravel(event.target.value as TravelChoice)}
          aria-describedby={`${ids}-travel-hint`}
        >
          <option value="unset">Not set (ask me each time)</option>
          <option value="fine">Fine</option>
          <option value="no">Not wanted</option>
        </NativeSelect>
        <p id={`${ids}-travel-hint`} className="text-muted-foreground text-xs">
          Answers &ldquo;Are you open to travel?&rdquo; on applications and counts toward fit
          scores. Not set leaves the question for you.
        </p>
      </div>

      <div className="grid gap-4 sm:grid-cols-3">
        <NumberField
          label="Minimum fit (%)"
          value={minFit}
          onChange={setMinFit}
          error={errors.minFit}
          max={100}
        />
        <NumberField
          label="Applications per day"
          value={applications}
          onChange={setApplications}
          error={errors.applications}
        />
        <NumberField
          label="Outreach emails per day"
          value={outreach}
          onChange={setOutreach}
          error={errors.outreach}
        />
      </div>

      <div className="space-y-1.5">
        <Label htmlFor={`${ids}-zone`}>Time zone</Label>
        <NativeSelect
          id={`${ids}-zone`}
          value={timezone}
          onChange={(event) => setTimezone(event.target.value)}
        >
          {zones.list.map((zone) => (
            <option key={zone} value={zone}>
              {zone}
            </option>
          ))}
        </NativeSelect>
      </div>

      <div className="space-y-1">
        <label className="flex items-center gap-2 text-sm">
          <input
            type="checkbox"
            checked={alertEmails}
            onChange={(event) => setAlertEmails(event.target.checked)}
            aria-describedby={`${ids}-alerts-hint`}
            className="accent-primary size-4"
          />
          Read job-alert emails
        </label>
        <p id={`${ids}-alerts-hint`} className="text-muted-foreground text-xs">
          Turning this off still leaves Gmail used for confirmations, codes and rejections.
        </p>
      </div>

      {save.isError ? (
        <p role="alert" className="text-destructive text-sm">
          {save.error.message}
        </p>
      ) : null}

      <div className="flex gap-2">
        <Button type="submit" disabled={save.isPending}>
          {initial ? "Save" : "Save preferences"}
        </Button>
        {onCancel ? (
          <Button type="button" variant="outline" onClick={onCancel} disabled={save.isPending}>
            Cancel
          </Button>
        ) : null}
      </div>
    </form>
  );
}

function FieldError({ id, children }: { id: string; children?: string }) {
  if (!children) return null;
  return (
    <p id={id} role="alert" className="text-destructive text-xs">
      {children}
    </p>
  );
}

function ListField({
  label,
  value,
  onChange,
  error,
  placeholder,
  hintId,
}: {
  hintId: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  error?: string;
  placeholder?: string;
}) {
  const id = useId();
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Textarea
        id={id}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        placeholder={placeholder}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${hintId} ${id}-error` : hintId}
      />
      <FieldError id={`${id}-error`}>{error}</FieldError>
    </div>
  );
}

function NumberField({
  label,
  value,
  onChange,
  error,
  max,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  error?: string;
  max?: number;
}) {
  const id = useId();
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        type="number"
        inputMode="numeric"
        min={0}
        max={max}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? `${id}-error` : undefined}
      />
      <FieldError id={`${id}-error`}>{error}</FieldError>
    </div>
  );
}
