"use client";

import { useId, useState, type FormEvent } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api/client";
import type { FormAnswer, FormField, PreparedForm } from "@/lib/api/types";
import { useEditAnswers } from "@/lib/queries/applications";
import { CHOICE_KINDS } from "@/lib/prepared-form";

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

/** What became of the school start he asked to save to his records, in words; null if nothing. */
function recordsNote(form: PreparedForm, key: string): string | null {
  const records = form.to_records ?? [];
  const record = records.find((r) => r.field_key === key) ?? records[0];
  if (!record) return null;
  if (record.saved) return "Saved this school’s start date to your records.";
  if (record.waiting_on) {
    return `Will save to your records once the start ${record.waiting_on} is answered.`;
  }
  return "Not saved to your records: they already have this school’s start, or the form names another school.";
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

export function AnswerEditor({
  field,
  answer,
  labelId,
  applicationId,
  offerRemember,
  rememberByDefault,
  offerRecords,
  onDone,
  onCancel,
}: {
  field: FormField;
  answer: FormAnswer | undefined;
  labelId: string;
  applicationId: string;
  /** Whether to offer saving the answer for every form asking this exact question. */
  offerRemember: boolean;
  /** Whether that offer starts ticked. */
  rememberByDefault: boolean;
  /** Whether to offer saving it to his records instead: a school's start date they lack. */
  offerRecords: boolean;
  onDone: () => void;
  onCancel: () => void;
}) {
  const [draft, setDraft] = useState<Draft>(() => initialDraft(field, answer));
  const [remember, setRemember] = useState(offerRemember && rememberByDefault);
  // A tick he gave before stays until the start is saved, so editing the answer keeps it.
  const [toRecords, setToRecords] = useState(answer?.to_records ?? false);
  const [error, setError] = useState<string | null>(null);
  const edit = useEditAnswers(applicationId);
  const errorId = useId();
  const isChoice = isChoiceField(field);
  // Only a single answer is saved for next time; ticking several boxes can't be.
  const canRemember = offerRemember && !offerRecords && !(Array.isArray(draft) && draft.length > 1);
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
      const form = await edit.mutateAsync([
        {
          field_key: field.key,
          value: isEmpty(draft) ? null : Array.isArray(draft) ? draft : draft.trim(),
          remember: canRemember && remember && !isEmpty(draft),
          save_to_records: offerRecords && toRecords && !isEmpty(draft),
        },
      ]);
      const note = recordsNote(form, field.key);
      if (note) toast.info(note);
      onDone();
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "not_rememberable") {
        // Only keeping it for every job was refused; the answer itself can still be saved.
        setRemember(false);
        setError(`${failure.message} Save again to keep it for this job only.`);
        return;
      }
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
      {canRemember && (
        <label className="text-muted-foreground flex items-center gap-2 text-xs">
          <input
            type="checkbox"
            checked={remember}
            onChange={(event) => setRemember(event.target.checked)}
          />
          Use this answer for this question on every job
        </label>
      )}
      {offerRecords && (
        <div className="text-muted-foreground text-xs">
          <label className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={toRecords}
              onChange={(event) => setToRecords(event.target.checked)}
            />
            Save to my records (forms only)
          </label>
          <p className="pl-5">
            Fills this school’s start date on later forms, never your resume. Saved once its month
            and year are both answered; ticking either one is enough.
          </p>
        </div>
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
