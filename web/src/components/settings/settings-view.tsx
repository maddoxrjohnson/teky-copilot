"use client";

import { type ReactNode, useEffect, useState } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardAction,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import { formatDateTime, plural, timeAgo } from "@/lib/format";
import type { AppSettings, GmailStatus, Preferences } from "@/lib/api/types";
import { gmailUse } from "@/lib/gmail";
import { useAppSettings, usePreferences } from "@/lib/queries/settings";

import { AtsAccountsCard } from "./ats-accounts-card";
import { CopilotCard } from "./copilot-card";
import { EssayDraftsCard } from "./essay-drafts-card";
import { PreferencesForm } from "./preferences-form";
import { ResumeModeCard } from "./resume-mode-card";
import { TermsBoxesCard } from "./terms-boxes-card";

export function SettingsView() {
  useGmailConnectedToast();
  return (
    <div className="max-w-3xl space-y-6">
      <p
        role="note"
        className="bg-muted/50 text-muted-foreground rounded-lg border px-3 py-2 text-sm"
      >
        Search preferences are edited here. The other settings come from the backend’s{" "}
        <code>TEKY_*</code> environment variables, so change them there. The extension’s pairings,
        the accounts Teky made and the watched companies are managed here too.
      </p>
      <PreferencesCard />
      <ResumeModeCard />
      <EssayDraftsCard />
      <TermsBoxesCard />
      <AppSettingsCards />
      <CopilotCard />
      <AtsAccountsCard />
    </div>
  );
}

function PreferencesCard() {
  const preferences = usePreferences();
  const settings = useAppSettings();
  // Editing waits for the settings so the demo never flashes an Edit button or a form.
  const canEdit = settings.isSuccess && !settings.data.demo;
  const [editing, setEditing] = useState(false);
  const missing =
    preferences.error instanceof ApiError && preferences.error.code === "preferences_missing";

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Search preferences</h2>
        </CardTitle>
        <CardDescription>What the fit scorer looks for.</CardDescription>
        {preferences.data && !editing && canEdit ? (
          <CardAction>
            {/* Not while refetching, so the form never opens from stale data. */}
            <Button
              size="sm"
              variant="outline"
              disabled={preferences.isFetching}
              onClick={() => setEditing(true)}
            >
              Edit
            </Button>
          </CardAction>
        ) : null}
      </CardHeader>
      <CardContent>
        {/* Data wins over a failed background refetch, so an open form stays open. */}
        {preferences.data ? (
          editing && canEdit ? (
            <PreferencesForm
              initial={preferences.data}
              onCancel={() => setEditing(false)}
              onSaved={() => setEditing(false)}
            />
          ) : (
            <PreferencesList preferences={preferences.data} />
          )
        ) : preferences.isPending ? (
          <CardSkeleton />
        ) : missing ? (
          settings.isPending ? (
            <CardSkeleton />
          ) : canEdit ? (
            <PreferencesForm initial={null} />
          ) : (
            <p className="text-muted-foreground text-sm">
              {settings.isSuccess
                ? "There are no preferences in the demo, and it can’t save any."
                : "There are no preferences yet. Reload once the settings load to add them."}
            </p>
          )
        ) : (
          <ErrorState
            title="Couldn’t read preferences."
            error={preferences.error}
            onRetry={preferences.refetch}
          />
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
      <Field label="Travel">
        {preferences.travel_ok == null ? "Not set" : preferences.travel_ok ? "Fine" : "Not wanted"}
      </Field>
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
            <h2>Applying</h2>
          </CardTitle>
          <CardDescription>
            Every application and email waits in the review queue for your approval.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <Fields>
            <Field label="Submitting">
              {s.apply_dry_run ? (
                "Dry run: Teky fills the form and stops before submit"
              ) : (
                <span className="text-amber-800 dark:text-amber-300">
                  Live: approved ATS applications are submitted
                </span>
              )}
            </Field>
            <Field label="Answers flagged below">
              {Math.round(s.apply_min_confidence * 100)}% confidence
            </Field>
            <Field label="Board-only jobs">
              LinkedIn, Handshake and Indeed jobs go to the copilot queue; you submit those
            </Field>
          </Fields>
        </CardContent>
      </Card>

      <GmailCard
        gmail={s.gmail}
        label={s.gmail_alert_label}
        lookback={s.gmail_lookback_days}
        alertEmails={s.alert_emails}
        sendersOnly={s.gmail_ats_senders_only}
        demo={s.demo}
      />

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
            <Field label="Checks every">{plural(s.ingest_interval_minutes, "minute")}</Field>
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

const WARN = "text-amber-800 dark:text-amber-300";

/** Google's consent sends the browser back here with ?gmail=connected. */
function useGmailConnectedToast() {
  useEffect(() => {
    const url = new URL(window.location.href);
    if (url.searchParams.get("gmail") !== "connected") return;
    toast.success("Gmail is connected");
    url.searchParams.delete("gmail");
    // So a reload doesn't say it again.
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  }, []);
}

function GmailCard({
  gmail,
  label,
  lookback,
  alertEmails,
  sendersOnly,
  demo,
}: {
  gmail: GmailStatus;
  label: string;
  lookback: number;
  alertEmails: boolean | null;
  sendersOnly: boolean;
  demo: boolean;
}) {
  const use = gmailUse(alertEmails);
  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Gmail</h2>
        </CardTitle>
        <CardDescription>{use.charAt(0).toUpperCase() + use.slice(1)}.</CardDescription>
        {demo ? null : (
          <CardAction>
            <Button size="sm" variant={gmail.connected ? "outline" : "default"} asChild>
              <a href={gmail.connect_url}>
                {gmail.connected ? "Reconnect Gmail" : "Connect Gmail"}
              </a>
            </Button>
          </CardAction>
        )}
      </CardHeader>
      <CardContent>
        <Fields>
          <Field label="Connection">
            {!gmail.connected ? (
              <span className={WARN}>Not connected</span>
            ) : gmail.expired ? (
              <span className={WARN}>Lapsed: Google no longer accepts the token</span>
            ) : (
              "Connected"
            )}
          </Field>
          {gmail.connected_at ? (
            <Field label="Connected on">{formatDateTime(gmail.connected_at)}</Field>
          ) : null}
          {/* Once lapsed, the date says nothing the connection line doesn't. */}
          {gmail.connected && !gmail.expired ? (
            <Field label="Good until">
              {gmail.expires_at ? (
                <span className={gmail.expires_soon ? WARN : undefined}>
                  {formatDateTime(gmail.expires_at)} ({timeAgo(gmail.expires_at)})
                </span>
              ) : (
                "Doesn’t expire"
              )}
            </Field>
          ) : null}
          {alertEmails === null ? null : (
            <Field label="Job-alert emails">{alertEmails ? "On" : "Off"}</Field>
          )}
          <Field label="Mail Teky searches">
            {sendersOnly
              ? "Job-application senders and companies you applied to"
              : "Whole inbox, for application mail"}
          </Field>
          <Field label="Gmail label">
            <code>{label}</code>
          </Field>
          <Field label="Looks back">{plural(lookback, "day")}</Field>
        </Fields>
      </CardContent>
    </Card>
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
