"use client";

import {
  CircleCheckIcon,
  ExternalLinkIcon,
  FileTextIcon,
  FlaskConicalIcon,
  InfoIcon,
  PencilIcon,
  TriangleAlertIcon,
} from "lucide-react";
import { useId, useState, type FormEvent } from "react";

import { ErrorState } from "@/components/error-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { NativeSelect } from "@/components/ui/native-select";
import { ApiError } from "@/lib/api/client";
import type {
  AnswerSource,
  Application,
  Blocker,
  FieldFill,
  FormAnswer,
  FormField,
  PreparedForm,
} from "@/lib/api/types";
import { formatDateTime, humanize, plural, timeAgo } from "@/lib/format";
import {
  ANSWERS_EDITABLE,
  PREPARABLE,
  isWorking,
  screenshotUrl,
  useEditAnswers,
  usePreparedForm,
  usePrepareApplication,
  useQueuedWork,
} from "@/lib/queries/applications";
import { useAppSettings } from "@/lib/queries/settings";
import { cn } from "@/lib/utils";

// Matches the backend default; the settings endpoint says what is actually in force.
const DEFAULT_MIN_CONFIDENCE = 0.75;
const CHOICE_KINDS = new Set<FormField["kind"]>(["select", "radio", "checkbox", "combobox"]);

const SOURCES: Record<AnswerSource, { label: string; tone: string }> = {
  profile: { label: "Profile", tone: "bg-sky-500/15 text-sky-800 dark:text-sky-300" },
  resume: { label: "Resume", tone: "bg-sky-500/15 text-sky-800 dark:text-sky-300" },
  answer_bank: {
    label: "Answer bank",
    tone: "bg-violet-500/15 text-violet-800 dark:text-violet-300",
  },
  llm: { label: "AI draft", tone: "bg-amber-500/15 text-amber-800 dark:text-amber-300" },
  default: { label: "Default", tone: "bg-muted text-muted-foreground" },
  human: { label: "You", tone: "bg-emerald-500/15 text-emerald-800 dark:text-emerald-300" },
};

export function FormPanel({ application }: { application: Application }) {
  const prepared = usePreparedForm(application.id);
  const settings = useAppSettings();
  const minConfidence = settings.data?.apply_min_confidence ?? DEFAULT_MIN_CONFIDENCE;

  return (
    <div className="space-y-4">
      {settings.data?.apply_dry_run && <DryRunBanner company={application.job.company_name} />}
      {prepared.isPending ? (
        <div className="space-y-3" aria-busy="true" aria-label="Loading the form">
          <Skeleton className="h-6 w-64" />
          <Skeleton className="h-48 w-full" />
        </div>
      ) : prepared.isError ? (
        <ErrorState
          title="Couldn’t load the form."
          error={prepared.error}
          onRetry={prepared.refetch}
        />
      ) : prepared.data === null ? (
        <NotPrepared application={application} />
      ) : (
        <Prepared application={application} form={prepared.data} minConfidence={minConfidence} />
      )}
    </div>
  );
}

function DryRunBanner({ company }: { company: string }) {
  return (
    <p
      role="note"
      className="flex items-start gap-2 rounded-lg border border-sky-500/40 bg-sky-500/10 p-3 text-sm text-sky-900 dark:text-sky-200"
    >
      <FlaskConicalIcon className="mt-0.5 size-4 shrink-0" aria-hidden />
      <span>
        <strong className="font-medium">Dry run is on.</strong> Approving fills in and checks the
        form, then stops before the submit button. Nothing is sent to {company}.
      </span>
    </p>
  );
}

function NotPrepared({ application }: { application: Application }) {
  if (application.channel !== "ats") {
    return (
      <p className="text-muted-foreground text-sm">
        Copilot applications are filled in by you on the posting, so Teky doesn’t prepare a form.
      </p>
    );
  }
  const canPrepare = PREPARABLE.includes(application.status);
  return (
    <div className="space-y-3 text-sm">
      <p className="text-muted-foreground">
        {canPrepare
          ? "Teky hasn’t filled in the application form yet."
          : "There’s no prepared form for this application."}
      </p>
      {canPrepare && <PrepareButton application={application} label="Fill in the form" />}
    </div>
  );
}

export function PrepareButton({ application, label }: { application: Application; label: string }) {
  const prepare = usePrepareApplication();
  const work = useQueuedWork(application.id);
  // Until the worker is done the page polls, so this flips back by itself.
  const filling = work?.kind === "prepare" && isWorking(application, work);
  return (
    <Button
      variant="outline"
      size="sm"
      disabled={prepare.isPending || filling}
      onClick={() => prepare.mutate(application.id)}
    >
      <FileTextIcon aria-hidden />
      {prepare.isPending ? "Queuing…" : filling ? "Filling in the form…" : label}
    </Button>
  );
}

type Row = {
  field: FormField;
  answer: FormAnswer | undefined;
  unansweredReason: string | undefined;
  issues: string[];
};

function rowsOf(form: PreparedForm, minConfidence: number): Row[] {
  const answers = new Map(form.answers.map((a) => [a.field_key, a]));
  const unanswered = new Map(form.unanswered.map((u) => [u.field_key, u.reason]));
  const fills = new Map(form.fill_report.map((f) => [f.field_key, f]));
  const missing = new Set(form.missing_required);

  return form.fields.map((field) => {
    const answer = answers.get(field.key);
    const unansweredReason = unanswered.get(field.key);
    const issues: string[] = [];
    if (missing.has(field.key)) issues.push(`Required: ${unansweredReason ?? "no answer"}`);
    // Once a person has set an answer, what the page showed for the old one no longer matters.
    if (answer && answer.source !== "human") {
      if (answer.confidence < minConfidence) issues.push("Low confidence");
      const fill = fills.get(field.key);
      if (fill && !fill.ok) issues.push(fillProblem(fill));
    }
    return { field, answer, unansweredReason, issues };
  });
}

function fillProblem(fill: FieldFill) {
  return fill.error ?? `The page shows ${display(fill.actual)}`;
}

function display(value: FormAnswer["value"] | FieldFill["actual"] | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  if (Array.isArray(value)) return value.length ? value.join(", ") : "—";
  if (typeof value === "object") {
    const name = value.path.split(/[\\/]/).pop();
    return `${value.kind === "resume" ? "Resume" : "Cover letter"}: ${name}`;
  }
  return value;
}

function Prepared({
  application,
  form,
  minConfidence,
}: {
  application: Application;
  form: PreparedForm;
  minConfidence: number;
}) {
  const rows = rowsOf(form, minConfidence);
  const editable = ANSWERS_EDITABLE.includes(application.status);
  const flagged = rows.filter((row) => row.issues.length > 0).length;
  const version = form.edited_at ?? form.prepared_at;

  return (
    <>
      <p className="text-muted-foreground flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
        <span>
          Filled in on {humanize(form.adapter)}{" "}
          <time dateTime={form.prepared_at} title={formatDateTime(form.prepared_at)}>
            {timeAgo(form.prepared_at)}
          </time>
        </span>
        {form.edited_at && (
          <span>
            Edited{" "}
            <time dateTime={form.edited_at} title={formatDateTime(form.edited_at)}>
              {timeAgo(form.edited_at)}
            </time>
          </span>
        )}
        <a
          href={form.form_url}
          target="_blank"
          rel="noreferrer"
          className="hover:text-foreground inline-flex items-center gap-1 underline-offset-2 hover:underline"
        >
          Open the form
          <ExternalLinkIcon className="size-3" aria-hidden />
          <span className="sr-only">(opens in a new tab)</span>
        </a>
      </p>
      {/* A fill that stopped short (an account wall, say) can be run again; answers a person
          gave are kept. */}
      {PREPARABLE.includes(application.status) && (
        <PrepareButton application={application} label="Fill in the form again" />
      )}

      <FormBlockers form={form} rows={rows} />
      {form.blockers.length === 0 && flagged === 0 && application.status === "pending_review" && (
        <p
          role="status"
          className="flex items-center gap-2 rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 text-sm text-emerald-900 dark:text-emerald-200"
        >
          <CircleCheckIcon className="size-4 shrink-0" aria-hidden />
          Every question has an answer Teky is sure of. Ready for approval.
        </p>
      )}

      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="w-2/5">Question</TableHead>
            <TableHead>Answer</TableHead>
            <TableHead>Source</TableHead>
            <TableHead className="w-28">Confidence</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => (
            <AnswerRow
              key={row.field.key}
              row={row}
              applicationId={application.id}
              editable={editable && row.field.kind !== "file"}
              minConfidence={minConfidence}
            />
          ))}
        </TableBody>
      </Table>

      <div className="grid gap-4 xl:grid-cols-2">
        {form.has_screenshot && (
          <Screenshot
            src={screenshotUrl(application.id, "prepared", version)}
            caption="The form as Teky filled it in, before submitting"
          />
        )}
        {form.has_final_screenshot && (
          <Screenshot
            src={screenshotUrl(application.id, "final", version)}
            caption={form.confirmation_text ?? "The page after the last submit or dry run"}
          />
        )}
      </div>
    </>
  );
}

function FormBlockers({ form, rows }: { form: PreparedForm; rows: Row[] }) {
  const byKey = new Map(rows.map((row) => [row.field.key, row]));
  const settled = (blocker: Blocker) =>
    blocker.field_key !== null &&
    blocker.field_key !== undefined &&
    byKey.get(blocker.field_key)?.answer?.source === "human";
  const open = form.blockers.filter((b) => !settled(b));
  const missing = form.missing_required.map((key) => byKey.get(key)?.field.label ?? key);
  if (form.blockers.length === 0 && missing.length === 0) return null;

  return (
    <section
      aria-label="Blockers"
      className="rounded-lg border border-orange-500/40 bg-orange-500/10 p-3 text-sm text-orange-900 dark:text-orange-200"
    >
      <p className="flex items-center gap-2 font-medium">
        <TriangleAlertIcon className="size-4 shrink-0" aria-hidden />
        {open.length > 0
          ? `Teky stopped before submitting: ${plural(open.length, "blocker")}`
          : missing.length > 0
            ? `${plural(missing.length, "required question")} still without an answer`
            : "Every blocker has been answered"}
      </p>
      {form.blockers.length > 0 && (
        <ul className="mt-2 space-y-1 pl-6">
          {form.blockers.map((blocker, index) => (
            <li
              key={`${blocker.reason}-${blocker.field_key ?? index}`}
              className={cn("list-disc", settled(blocker) && "line-through opacity-70")}
            >
              {blocker.detail}
              {settled(blocker) && <span className="sr-only"> (answered)</span>}
            </li>
          ))}
        </ul>
      )}
      {missing.length > 0 && open.length > 0 && (
        <p className="mt-2">Still unanswered: {missing.join(", ")}</p>
      )}
    </section>
  );
}

function AnswerRow({
  row,
  applicationId,
  editable,
  minConfidence,
}: {
  row: Row;
  applicationId: string;
  editable: boolean;
  minConfidence: number;
}) {
  const { field, answer, unansweredReason, issues } = row;
  const flagged = issues.length > 0;
  // A flagged row opens in the editor until the person saves or closes it.
  const [editing, setEditing] = useState<boolean | null>(null);
  const labelId = useId();
  const showEditor = editable && (editing ?? flagged);

  return (
    <TableRow
      data-flagged={flagged || undefined}
      className={cn(flagged && "bg-amber-500/10 hover:bg-amber-500/15")}
    >
      <TableCell className="align-top whitespace-normal">
        <span id={labelId} className="font-medium">
          {field.label}
        </span>
        {field.required && (
          <>
            <span className="text-muted-foreground" aria-hidden>
              {" "}
              *
            </span>
            <span className="sr-only"> (required)</span>
          </>
        )}
        {field.help_text && (
          <span className="text-muted-foreground block text-xs">{field.help_text}</span>
        )}
        {issues.map((issue) => (
          <span
            key={issue}
            className="mt-1 flex items-center gap-1 text-xs font-medium text-amber-800 dark:text-amber-300"
          >
            <TriangleAlertIcon className="size-3 shrink-0" aria-hidden />
            {issue}
          </span>
        ))}
      </TableCell>
      <TableCell className="align-top whitespace-pre-line">
        {showEditor ? (
          <AnswerEditor
            field={field}
            answer={answer}
            labelId={labelId}
            applicationId={applicationId}
            onDone={() => setEditing(false)}
            onCancel={() => setEditing(false)}
          />
        ) : (
          <span className="flex items-start gap-2">
            <span className="min-w-0 flex-1 break-words whitespace-pre-wrap">
              {answer ? (
                display(answer.value)
              ) : (
                <span className="text-muted-foreground">
                  No answer{unansweredReason ? `: ${unansweredReason}` : ""}
                </span>
              )}
            </span>
            {editable && (
              <Button
                variant="ghost"
                size="icon-xs"
                onClick={() => setEditing(true)}
                aria-label={`Edit the answer to “${field.label}”`}
              >
                <PencilIcon aria-hidden />
              </Button>
            )}
          </span>
        )}
      </TableCell>
      <TableCell className="align-top">
        {answer && (
          <span className="inline-flex items-center gap-1">
            <Badge variant="secondary" className={SOURCES[answer.source].tone}>
              {SOURCES[answer.source].label}
            </Badge>
            {answer.rationale && (
              <span title={answer.rationale} className="text-muted-foreground inline-flex">
                <InfoIcon className="size-3.5" aria-hidden />
                <span className="sr-only">Why: {answer.rationale}</span>
              </span>
            )}
          </span>
        )}
      </TableCell>
      <TableCell className="align-top">
        {answer && (
          <ConfidenceMeter value={answer.confidence} low={answer.confidence < minConfidence} />
        )}
      </TableCell>
    </TableRow>
  );
}

function ConfidenceMeter({ value, low }: { value: number; low: boolean }) {
  const percent = Math.round(value * 100);
  return (
    <span className="flex items-center gap-2">
      <span
        role="meter"
        aria-label="Confidence"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        aria-valuetext={`${percent}%${low ? ", low" : ""}`}
        className="bg-muted h-1.5 w-14 overflow-hidden rounded-full"
      >
        <span
          className={cn("block h-full rounded-full", low ? "bg-amber-500" : "bg-emerald-500")}
          style={{ width: `${percent}%` }}
        />
      </span>
      <span
        className={cn(
          "text-xs tabular-nums",
          low && "font-medium text-amber-800 dark:text-amber-300",
        )}
      >
        {percent}%
      </span>
    </span>
  );
}

type Draft = string | string[];

const LONG_ANSWER = 60;

function isChoiceField(field: FormField) {
  return CHOICE_KINDS.has(field.kind) && field.options.length > 0;
}

function isEmpty(draft: Draft) {
  return Array.isArray(draft) ? draft.length === 0 : draft.trim() === "";
}

function initialDraft(field: FormField, answer: FormAnswer | undefined): Draft {
  const value = answer?.value;
  if (field.kind === "checkbox" && field.options.length > 0) {
    if (Array.isArray(value)) return value;
    return typeof value === "string" && value ? [value] : [];
  }
  return typeof value === "string" ? value : "";
}

/** What's wrong with the draft, checked before it goes to the server; null when it can be saved. */
function validateDraft(field: FormField, draft: Draft): string | null {
  if (isEmpty(draft)) return field.required ? "This question needs an answer." : null;
  if (isChoiceField(field)) {
    const picked = Array.isArray(draft) ? draft : [draft];
    const unknown = picked.filter((value) => !field.options.includes(value));
    if (unknown.length) return "Pick one of the form’s options.";
    return null;
  }
  const text = draft as string;
  if (field.kind === "email" && !/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(text.trim())) {
    return "That isn’t an email address.";
  }
  if (field.kind === "url") {
    try {
      new URL(text.trim());
    } catch {
      return "That isn’t a full link (it should start with https://).";
    }
  }
  return null;
}

function AnswerEditor({
  field,
  answer,
  labelId,
  applicationId,
  onDone,
  onCancel,
}: {
  field: FormField;
  answer: FormAnswer | undefined;
  labelId: string;
  applicationId: string;
  onDone: () => void;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useState<Draft>(() => initialDraft(field, answer));
  const [error, setError] = useState<string | null>(null);
  const edit = useEditAnswers(applicationId);
  const errorId = useId();
  const isChoice = isChoiceField(field);
  // Forms often ask open questions through one-line inputs; a long answer needs room to read.
  // Decided once, so the box doesn't swap out from under the cursor while typing.
  const [multiline] = useState(
    () => field.kind === "textarea" || (typeof draft === "string" && draft.length > LONG_ANSWER),
  );

  async function save(event: FormEvent) {
    event.preventDefault();
    const problem = validateDraft(field, draft);
    setError(problem);
    if (problem) return;
    try {
      await edit.mutateAsync([
        {
          field_key: field.key,
          value: isEmpty(draft) ? null : Array.isArray(draft) ? draft : draft.trim(),
        },
      ]);
      onDone();
    } catch (failure) {
      setError(
        failure instanceof ApiError && failure.code === "answers_locked"
          ? "This application is past review; its answers can’t change now."
          : failure instanceof Error
            ? failure.message
            : "Couldn’t save the answer.",
      );
    }
  }

  const common = {
    "aria-labelledby": labelId,
    "aria-invalid": error ? true : undefined,
    "aria-describedby": error ? errorId : undefined,
  } as const;

  return (
    <form onSubmit={save} className="space-y-2" noValidate>
      {isChoice && field.kind === "checkbox" ? (
        <fieldset aria-labelledby={labelId} className="space-y-1">
          {field.options.map((option) => {
            const picked = Array.isArray(draft) && draft.includes(option);
            return (
              <label key={option} className="flex items-center gap-2 text-sm">
                <input
                  type="checkbox"
                  checked={picked}
                  onChange={() =>
                    setDraft((current) => {
                      const list = Array.isArray(current) ? current : [];
                      return picked ? list.filter((v) => v !== option) : [...list, option];
                    })
                  }
                />
                {option}
              </label>
            );
          })}
        </fieldset>
      ) : isChoice ? (
        <NativeSelect
          {...common}
          value={typeof draft === "string" ? draft : ""}
          onChange={(event) => setDraft(event.target.value)}
        >
          <option value="">Choose…</option>
          {field.options.map((option) => (
            <option key={option} value={option}>
              {option}
            </option>
          ))}
        </NativeSelect>
      ) : multiline ? (
        <Textarea
          {...common}
          value={draft as string}
          onChange={(event) => setDraft(event.target.value)}
        />
      ) : (
        <Input
          {...common}
          type={
            field.kind === "date"
              ? "date"
              : field.kind === "email"
                ? "email"
                : field.kind === "url"
                  ? "url"
                  : "text"
          }
          value={draft as string}
          onChange={(event) => setDraft(event.target.value)}
        />
      )}
      {error && (
        <p id={errorId} role="alert" className="text-destructive text-xs">
          {error}
        </p>
      )}
      <span className="flex gap-2">
        <Button type="submit" size="xs" disabled={edit.isPending}>
          {edit.isPending ? "Saving…" : "Save"}
        </Button>
        <Button type="button" variant="ghost" size="xs" onClick={onCancel}>
          Cancel
        </Button>
      </span>
    </form>
  );
}

function Screenshot({ src, caption }: { src: string; caption: string }) {
  return (
    <figure className="space-y-2">
      <div className="bg-muted max-h-[32rem] overflow-auto rounded-lg border">
        {/* The API serves these at whatever size the page was; next/image would need it up front. */}
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img src={src} alt={caption} className="w-full" loading="lazy" />
      </div>
      <figcaption className="text-muted-foreground text-xs">{caption}</figcaption>
    </figure>
  );
}
