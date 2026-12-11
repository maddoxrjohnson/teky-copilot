"use client";

import {
  CircleCheckIcon,
  ExternalLinkIcon,
  FlaskConicalIcon,
  InfoIcon,
  PencilIcon,
  Trash2Icon,
  TriangleAlertIcon,
} from "lucide-react";
import { useId, useState } from "react";

import { ErrorState } from "@/components/error-state";
import { ExternalLink } from "@/components/external-link";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { AnswerSource, Application, Blocker, FormAnswer, PreparedForm } from "@/lib/api/types";
import { WITH_A_PERSON, canEditAnswers, canPrepare } from "@/lib/application-actions";
import { formatDateTime, humanize, plural, timeAgo } from "@/lib/format";
import { DEFAULT_MIN_CONFIDENCE, display, rowsOf, type Row } from "@/lib/prepared-form";
import {
  screenshotUrl,
  useEditAnswers,
  useLastPropagated,
  usePreparedForm,
} from "@/lib/queries/applications";
import { useAppSettings } from "@/lib/queries/settings";
import { cn } from "@/lib/utils";

import { AnswerEditor } from "./answer-editor";
import { PrepareButton } from "./prepare-button";
import { ScreenshotViewer } from "./screenshot-viewer";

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
      {settings.data?.apply_dry_run && application.channel === "ats" && (
        <DryRunBanner company={application.job.company_name} />
      )}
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
        // A new prepare starts afresh, so a note about copies from before it goes.
        <Prepared
          key={prepared.data.prepared_at}
          application={application}
          form={prepared.data}
          minConfidence={minConfidence}
        />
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
  if (application.channel !== "ats" || application.chrome_only) {
    return (
      <p className="text-muted-foreground text-sm">
        Open the posting in your Chrome and click Fill in the Teky extension. Teky reads the form
        and puts its answers here for you to approve before anything is filled in.
      </p>
    );
  }
  const preparable = canPrepare(application);
  return (
    <div className="space-y-3 text-sm">
      <p className="text-muted-foreground">
        {preparable
          ? "Teky hasn’t filled in the application form yet."
          : "There’s no prepared form for this application."}
      </p>
      {preparable && <PrepareButton application={application} label="Fill in the form" />}
    </div>
  );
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
  const editable = canEditAnswers(application);
  const flagged = rows.filter((row) => row.issues.length > 0).length;
  const version = form.edited_at ?? form.prepared_at;

  return (
    <>
      <p className="text-muted-foreground flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
        <span>
          {form.adapter === "extension"
            ? "Read in your Chrome"
            : `Filled in on ${humanize(form.adapter)}`}{" "}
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
        <ExternalLink
          href={form.form_url}
          className="hover:text-foreground inline-flex items-center gap-1 underline-offset-2 hover:underline"
        >
          Open the form
          <ExternalLinkIcon className="size-3" aria-hidden />
        </ExternalLink>
      </p>
      {/* A fill that stopped short (an account wall, say) can be run again; answers a person
          gave are kept. */}
      {canPrepare(application) && (
        <PrepareButton application={application} label="Fill in the form again" />
      )}

      <FormBlockers application={application} form={form} rows={rows} />
      <CopiedNote applicationId={application.id} />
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
              removable={editable}
              minConfidence={minConfidence}
            />
          ))}
        </TableBody>
      </Table>

      <div className="grid gap-4 xl:grid-cols-2">
        {form.has_screenshot && (
          <ScreenshotViewer
            src={screenshotUrl(application.id, "prepared", version)}
            caption="The form as Teky filled it in, before submitting"
          />
        )}
        {form.has_final_screenshot && (
          <ScreenshotViewer
            src={screenshotUrl(application.id, "final", version)}
            caption={form.confirmation_text ?? "The page after the last submit or dry run"}
          />
        )}
      </div>
    </>
  );
}

function FormBlockers({
  application,
  form,
  rows,
}: {
  application: Application;
  form: PreparedForm;
  rows: Row[];
}) {
  const byKey = new Map(rows.map((row) => [row.field.key, row]));
  const settled = (blocker: Blocker) =>
    blocker.field_key !== null &&
    blocker.field_key !== undefined &&
    byKey.get(blocker.field_key)?.answer?.source === "human";
  const open = form.blockers.filter((b) => !settled(b));
  const missing = form.missing_required.map((key) => byKey.get(key)?.field.label ?? key);
  if (form.blockers.length === 0 && missing.length === 0) return null;
  // A page problem on the refill (a new field, a value that didn't stick) sends it back with
  // nothing left to answer. The reason prepare gave (the blockers themselves) and the dry run's
  // stop aren't that.
  const reason = WITH_A_PERSON.includes(application.status) ? application.failure_reason : null;
  const stuck =
    reason &&
    reason !== form.blockers.map((b) => b.detail).join("; ") &&
    reason !== "dry run: ready to submit"
      ? reason
      : null;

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
            : stuck
              ? `Every blocker has been answered, but Teky still stopped: ${stuck}`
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
  removable,
  minConfidence,
}: {
  row: Row;
  applicationId: string;
  editable: boolean;
  removable: boolean;
  minConfidence: number;
}) {
  const { field, answer, unansweredReason, issues } = row;
  const flagged = issues.length > 0;
  // A flagged row opens in the editor until the person saves or closes it.
  const [editing, setEditing] = useState<boolean | null>(null);
  const labelId = useId();
  const edit = useEditAnswers(applicationId);
  // A file can't be edited, but a letter Teky wrote can be taken away; the field then stops again.
  const drafted =
    removable &&
    answer?.source === "llm" &&
    typeof answer.value === "object" &&
    !Array.isArray(answer.value) &&
    answer.value.kind === "cover_letter";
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
            offerRemember={
              field.rememberable &&
              // A remembered answer can be wrong, and saving another replaces it.
              (!answer || answer.confidence < minConfidence || answer.source === "answer_bank")
            }
            // Correcting a remembered answer ticked would replace it on every other form too.
            rememberByDefault={field.remember_by_default && answer?.source !== "answer_bank"}
            offerRecords={field.savable_to_records}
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
            {drafted && (
              <Button
                variant="ghost"
                size="icon-xs"
                disabled={edit.isPending}
                onClick={() =>
                  edit.mutate([
                    { field_key: field.key, value: null, remember: false, save_to_records: false },
                  ])
                }
                aria-label={`Remove the drafted cover letter for “${field.label}”`}
              >
                <Trash2Icon aria-hidden />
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
        {answer?.reused && (
          <span className="text-muted-foreground mt-1 block text-xs">
            {reusedFrom(answer.reused)}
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

function CopiedNote({ applicationId }: { applicationId: string }) {
  const [shownSince] = useState(() => Date.now());
  const propagated = useLastPropagated(applicationId, shownSince);
  if (!propagated || (propagated.filled.length === 0 && propagated.skipped.length === 0)) {
    return null;
  }
  const { filled, skipped } = propagated;
  return (
    <div role="status" aria-label="Copied answers" className="rounded-lg border p-3 text-sm">
      {filled.length > 0 && <p>Also answered on {plural(filled.length, "other application")}.</p>}
      {skipped.length > 0 && (
        <details>
          <summary className="cursor-pointer">Not copied to {skipped.length}</summary>
          <ul className="text-muted-foreground mt-1 list-disc pl-5">
            {skipped.map((s) => (
              <li key={`${s.application_id}${s.field_key}`}>
                {s.company}: {s.why}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function reusedFrom(reused: NonNullable<FormAnswer["reused"]>): string {
  if (reused.how !== "copied") return `From your saved answer: '${reused.wording}'`;
  return reused.company
    ? `Copied from your answer on ${reused.company}'s application`
    : `Copied from your answer to '${reused.wording}'`;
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
