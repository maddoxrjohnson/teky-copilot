"use client";

import Link from "next/link";
import { useId, useState, type FormEvent } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { FormError, TextField } from "@/components/onboarding/fields";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardAction, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { ApiError } from "@/lib/api/client";
import type { SavedAnswerIn, SavedQuestion, SavedQuestions } from "@/lib/api/types";
import { useAnswerQuestions, useForgetRemembered, useSaveAnswer } from "@/lib/queries/answers";
import { useAppSettings } from "@/lib/queries/settings";

const STATUS: Record<SavedQuestion["status"], { label: string; variant: "secondary" | "outline" }> =
  {
    answered: { label: "Answered", variant: "secondary" },
    ask_each_time: { label: "Asked each time", variant: "outline" },
    unanswered: { label: "Not answered", variant: "outline" },
  };

type Draft = { text: string; min: string; max: string; currency: string };

function draftOf(question: SavedQuestion): Draft {
  const { answer } = question;
  if (answer !== null && typeof answer === "object") {
    return {
      text: "",
      min: String(answer.min),
      max: String(answer.max),
      currency: answer.currency,
    };
  }
  return { text: answer ?? question.suggested ?? "", min: "", max: "", currency: "USD" };
}

/** The answer to send, or null while the draft isn't one yet. */
function answerOf(question: SavedQuestion, draft: Draft): SavedAnswerIn["answer"] | null {
  if (question.kind !== "salary_range") return draft.text.trim() || null;
  const min = Number(draft.min);
  const max = Number(draft.max);
  if (!draft.min || !draft.max || !Number.isInteger(min) || !Number.isInteger(max)) return null;
  if (min < 0 || min > max) return null;
  return { min, max, currency: draft.currency };
}

export function AnswersView() {
  const settings = useAppSettings();
  const questions = useAnswerQuestions();

  if (questions.isPending) return <Skeleton className="h-96 w-full" />;
  if (questions.isError) {
    if (questions.error instanceof ApiError && questions.error.code === "profile_missing") {
      return (
        <p role="status" className="rounded-lg border p-6 text-sm">
          Save your details first, on the{" "}
          <Link href="/onboarding" className="font-medium underline underline-offset-3">
            A few questions
          </Link>{" "}
          step of setup, then come back here.
        </p>
      );
    }
    return (
      <ErrorState
        title="Couldn’t load your answers."
        error={questions.error}
        onRetry={questions.refetch}
      />
    );
  }

  const list = questions.data.questions;
  const demo = settings.data?.demo ?? false;
  return (
    <div className="space-y-4">
      <p className="text-muted-foreground text-sm">
        {questions.data.unanswered === 0
          ? "Every question has an answer or is left for you to answer on each form."
          : `${questions.data.unanswered} of ${list.length} still need an answer.`}{" "}
        Skipped questions stay unanswered, and forms keep stopping on them.
      </p>
      {demo ? (
        <p role="status" className="text-muted-foreground text-sm">
          The demo can’t save answers.
        </p>
      ) : null}
      {list.map((question, index) => (
        <QuestionCard
          key={question.id}
          question={question}
          next={list[index + 1]?.id ?? null}
          demo={demo}
        />
      ))}
      {questions.data.remembered.length > 0 ? (
        <Remembered remembered={questions.data.remembered} demo={demo} />
      ) : null}
    </div>
  );
}

function cardId(id: string) {
  return `answer-${id}`;
}

function Remembered({
  remembered,
  demo,
}: {
  remembered: SavedQuestions["remembered"];
  demo: boolean;
}) {
  const forget = useForgetRemembered();
  const headingId = useId();
  return (
    <section aria-labelledby={headingId} className="space-y-2 pt-2">
      <h2 id={headingId} className="font-medium">
        Remembered from review
      </h2>
      <p className="text-muted-foreground text-sm">
        Answers you chose to use on every job. Each fills only a question worded exactly the same.
      </p>
      <ul className="divide-y rounded-lg border">
        {remembered.map((entry) => (
          <li key={entry.wording} className="flex items-start gap-3 p-3 text-sm">
            <span className="min-w-0 flex-1 break-words">
              <span className="block">{entry.wording}</span>
              <span className="text-muted-foreground block">{entry.answer}</span>
            </span>
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={demo || forget.isPending}
              onClick={() => forget.mutate(entry.wording)}
            >
              Remove
            </Button>
          </li>
        ))}
      </ul>
    </section>
  );
}

function QuestionCard({
  question,
  next,
  demo,
}: {
  question: SavedQuestion;
  next: string | null;
  demo: boolean;
}) {
  const [draft, setDraft] = useState<Draft>(() => draftOf(question));
  const save = useSaveAnswer();
  const ids = useId();
  const answer = answerOf(question, draft);
  const status = STATUS[question.status];

  function send(body: SavedAnswerIn, message: string) {
    save.mutate({ id: question.id, body }, { onSuccess: () => toast.success(message) });
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (answer !== null) send({ answer, ask_each_time: false }, "Answer saved");
  }

  function skip() {
    if (next) document.getElementById(cardId(next))?.focus();
  }

  return (
    <Card id={cardId(question.id)} tabIndex={-1}>
      <CardHeader>
        <CardTitle>
          <h2 id={`${ids}-prompt`} className="leading-snug">
            {question.prompt}
          </h2>
        </CardTitle>
        <CardAction>
          <Badge variant={status.variant}>{status.label}</Badge>
        </CardAction>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="space-y-3">
          <Control question={question} draft={draft} onChange={setDraft} labelledBy={ids} />
          <FormError error={save.error} />
          <div className="flex flex-wrap gap-2">
            <Button type="submit" size="sm" disabled={demo || answer === null || save.isPending}>
              Save
            </Button>
            {question.can_ask_each_time ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={demo || question.status === "ask_each_time" || save.isPending}
                onClick={() =>
                  send({ answer: null, ask_each_time: true }, "Teky will ask you on each form")
                }
              >
                Ask me each time
              </Button>
            ) : null}
            {next ? (
              <Button type="button" size="sm" variant="ghost" onClick={skip}>
                Skip
              </Button>
            ) : null}
          </div>
        </form>
      </CardContent>
    </Card>
  );
}

function Control({
  question,
  draft,
  onChange,
  labelledBy,
}: {
  question: SavedQuestion;
  draft: Draft;
  onChange: (draft: Draft) => void;
  labelledBy: string;
}) {
  const set = (update: Partial<Draft>) => onChange({ ...draft, ...update });
  switch (question.kind) {
    case "choice":
      return (
        <fieldset aria-labelledby={`${labelledBy}-prompt`} className="space-y-1.5">
          <div className="flex flex-wrap gap-4">
            {question.options.map((option) => (
              <label key={option} className="flex items-center gap-2 text-sm">
                <input
                  type="radio"
                  name={`${labelledBy}-choice`}
                  checked={draft.text === option}
                  onChange={() => set({ text: option })}
                  className="accent-primary size-4"
                />
                {option}
              </label>
            ))}
          </div>
          {question.hint ? <p className="text-muted-foreground text-xs">{question.hint}</p> : null}
        </fieldset>
      );
    case "salary_range":
      return (
        <div className="grid gap-3 sm:grid-cols-2">
          <TextField
            label="Lowest salary"
            type="number"
            inputMode="numeric"
            hint="US dollars a year"
            value={draft.min}
            onChange={(min) => set({ min })}
          />
          <TextField
            label="Highest salary"
            type="number"
            inputMode="numeric"
            value={draft.max}
            onChange={(max) => set({ max })}
          />
        </div>
      );
    case "date":
      return (
        <TextField
          label="Date"
          type="date"
          hint={question.hint ?? undefined}
          value={draft.text}
          onChange={(text) => set({ text })}
        />
      );
    default:
      return (
        <TextField
          label="Answer"
          hint={question.hint ?? undefined}
          value={draft.text}
          onChange={(text) => set({ text })}
        />
      );
  }
}
