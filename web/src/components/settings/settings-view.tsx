"use client";

import type { ReactNode } from "react";

import { ErrorState } from "@/components/error-state";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import type { AppSettings, Preferences } from "@/lib/api/types";
import { useAppSettings, usePreferences } from "@/lib/queries/settings";

import { CopilotCard } from "./copilot-card";

type ReviewMode = AppSettings["review_mode_apply"];

const REVIEW_MODES = [
  { name: "Applications", key: "review_mode_apply" },
  { name: "Email outreach", key: "review_mode_email" },
  { name: "LinkedIn outreach", key: "review_mode_linkedin" },
] as const;

const MODE_DESCRIPTIONS: Record<ReviewMode, string> = {
  all: "Everything waits for your approval.",
  low_confidence: "Only items Teky is unsure about wait for you.",
  none: "Nothing waits; items go out on their own.",
};

export function SettingsView() {
  return (
    <div className="max-w-3xl space-y-6">
      <p
        role="note"
        className="bg-muted/50 text-muted-foreground rounded-lg border px-3 py-2 text-sm"
      >
        Preferences come from <code>preferences.yaml</code> and the rest from the backend’s{" "}
        <code>TEKY_*</code> environment variables, so change them there. Only the extension’s
        pairings are managed here.
      </p>
      <PreferencesCard />
      <AppSettingsCards />
      <CopilotCard />
    </div>
  );
}

function PreferencesCard() {
  const preferences = usePreferences();

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Search preferences</h2>
        </CardTitle>
        <CardDescription>What the fit scorer looks for, from preferences.yaml.</CardDescription>
      </CardHeader>
      <CardContent>
        {preferences.isPending ? (
          <CardSkeleton />
        ) : preferences.isError ? (
          preferences.error instanceof ApiError &&
          preferences.error.code === "preferences_missing" ? (
            <p className="text-muted-foreground text-sm">
              There is no <code>preferences.yaml</code> yet. Copy{" "}
              <code>preferences.example.yaml</code> next to it and edit it.
            </p>
          ) : (
            <ErrorState
              title="Couldn’t read preferences."
              error={preferences.error}
              onRetry={preferences.refetch}
            />
          )
        ) : (
          <PreferencesList preferences={preferences.data} />
        )}
      </CardContent>
    </Card>
  );
}

function PreferencesList({ preferences }: { preferences: Preferences }) {
  const { excluded_keywords: excluded, daily_caps: caps } = preferences;
  return (
    <Fields>
      <Field label="Titles">
        <Tags values={preferences.titles} />
      </Field>
      <Field label="Keywords">
        <Tags values={preferences.keywords} />
      </Field>
      <Field label="Excluded in titles">
        <Tags values={excluded.title} />
      </Field>
      <Field label="Excluded anywhere">
        <Tags values={excluded.anywhere} />
      </Field>
      <Field label="Locations">
        {preferences.locations.length ? <Tags values={preferences.locations} /> : "Anywhere"}
      </Field>
      <Field label="Remote">{preferences.remote_ok ? "Welcome" : "Not wanted"}</Field>
      <Field label="Minimum fit">{Math.round(preferences.min_fit_score * 100)}%</Field>
      <Field label="Daily caps">
        {caps.applications_per_day} applications, {caps.outreach_per_day} outreach messages
      </Field>
      <Field label="Time zone">{preferences.timezone}</Field>
    </Fields>
  );
}

function AppSettingsCards() {
  const settings = useAppSettings();

  if (settings.isPending) return <CardSkeleton />;
  if (settings.isError) {
    return (
      <ErrorState
        title="Couldn’t load settings."
        error={settings.error}
        onRetry={settings.refetch}
      />
    );
  }
  const s = settings.data;

  return (
    <>
      <Card>
        <CardHeader>
          <CardTitle>
            <h2>Review modes</h2>
          </CardTitle>
          <CardDescription>
            How much goes through the review queue before leaving the machine.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <ul className="divide-y rounded-lg border">
            {REVIEW_MODES.map((mode) => (
              <li key={mode.key} className="flex items-center justify-between gap-4 px-3 py-2">
                <div>
                  <p className="font-medium">{mode.name}</p>
                  <p className="text-muted-foreground text-xs">{MODE_DESCRIPTIONS[s[mode.key]]}</p>
                </div>
                <Badge variant="secondary">
                  <code>{s[mode.key]}</code>
                </Badge>
              </li>
            ))}
          </ul>
        </CardContent>
      </Card>

      <OutreachCard settings={s} />

      <Card>
        <CardHeader>
          <CardTitle>
            <h2>Running</h2>
          </CardTitle>
        </CardHeader>
        <CardContent>
          <Fields>
            <Field label="Environment">
              <Badge variant="outline">{s.env}</Badge>
            </Field>
            <Field label="Gmail label">
              <code>{s.gmail_alert_label}</code>
            </Field>
            <Field label="Looks back">{plural(s.gmail_lookback_days, "day")}</Field>
            <Field label="Checks every">{plural(s.ingest_interval_minutes, "minute")}</Field>
            <Field label="Daily caps">
              {s.daily_caps
                ? `${s.daily_caps.applications_per_day} applications, ${s.daily_caps.outreach_per_day} outreach messages`
                : "Unknown until preferences.yaml loads"}
            </Field>
            <Field label="Smart model">
              <code>{s.llm_model_smart}</code>
            </Field>
            <Field label="Fast model">
              <code>{s.llm_model_fast}</code>
            </Field>
            <Field label="LLM key">
              {s.llm_configured ? (
                "Set"
              ) : (
                <span className="text-amber-800 dark:text-amber-300">
                  Not set, so tailoring and scoring can’t run
                </span>
              )}
            </Field>
          </Fields>
        </CardContent>
      </Card>
    </>
  );
}

const OPTIONAL_KEYS = [
  {
    name: "Brave Search",
    env: "TEKY_BRAVE_API_KEY",
    key: "brave_configured",
    without: "web search for recruiters and alumni is skipped",
  },
  {
    name: "GitHub token",
    env: "TEKY_GITHUB_TOKEN",
    key: "github_configured",
    without: "GitHub is searched at the anonymous rate limit",
  },
  {
    name: "Hunter",
    env: "TEKY_HUNTER_API_KEY",
    key: "hunter_configured",
    without: "guessed addresses stay unverified",
  },
] as const;

function hour(value: number) {
  return `${value.toString().padStart(2, "0")}:00`;
}

function OutreachCard({ settings: s }: { settings: AppSettings }) {
  const outreach = s.outreach;
  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Outreach</h2>
        </CardTitle>
        <CardDescription>
          Emails go out from your own Gmail as plain text, only after you approve them.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <Fields>
          <Field label="Gmail sending">
            {s.gmail_send_blocker ? (
              <span className="text-amber-800 dark:text-amber-300">{s.gmail_send_blocker}</span>
            ) : (
              "Connected and allowed to send"
            )}
          </Field>
          <Field label="Email cap">
            {s.daily_caps ? `${s.daily_caps.outreach_per_day} a day` : "Unknown"}
          </Field>
          {outreach ? (
            <>
              <Field label="Sending hours">
                Weekdays {hour(outreach.work_start_hour)}–{hour(outreach.work_end_hour)}
                {s.timezone ? ` ${s.timezone}` : ""}
              </Field>
              <Field label="Follow-up">
                One, after {plural(outreach.follow_up_after_business_days, "business day")} with no
                reply
              </Field>
              <Field label="Connection notes">
                Up to {outreach.connection_note_chars} characters
              </Field>
              <Field label="Suggestions">
                {outreach.auto_suggest
                  ? "On: approved or submitted applications get drafts for the top 2 people"
                  : "Off"}
              </Field>
            </>
          ) : (
            <Field label="Hours">Unknown until preferences.yaml loads</Field>
          )}
        </Fields>
        <ul aria-label="Optional keys" className="divide-y rounded-lg border">
          {OPTIONAL_KEYS.map((key) => (
            <li key={key.key} className="flex items-center justify-between gap-4 px-3 py-2">
              <div>
                <p className="font-medium">{key.name}</p>
                <p className="text-muted-foreground text-xs">
                  <code>{key.env}</code>
                  {s[key.key] ? "" : `: without it, ${key.without}`}
                </p>
              </div>
              <Badge variant={s[key.key] ? "secondary" : "outline"}>
                {s[key.key] ? "Set" : "Not set"}
              </Badge>
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}

function plural(count: number, unit: string) {
  return `${count} ${unit}${count === 1 ? "" : "s"}`;
}

function Fields({ children }: { children: ReactNode }) {
  return <dl className="grid gap-x-6 gap-y-3 text-sm sm:grid-cols-[10rem_1fr]">{children}</dl>;
}

function Field({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="contents">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0">{children}</dd>
    </div>
  );
}

function Tags({ values }: { values: string[] }) {
  if (!values.length) return <span className="text-muted-foreground">None</span>;
  return (
    <ul className="flex flex-wrap gap-1">
      {values.map((value) => (
        <li key={value}>
          <Badge variant="outline">{value}</Badge>
        </li>
      ))}
    </ul>
  );
}

function CardSkeleton() {
  return (
    <div className="space-y-2" aria-busy="true" aria-label="Loading">
      <Skeleton className="h-4 w-1/3" />
      <Skeleton className="h-4 w-2/3" />
      <Skeleton className="h-4 w-1/2" />
    </div>
  );
}
