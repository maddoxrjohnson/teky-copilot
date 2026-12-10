"use client";

import Link from "next/link";
import { useId, useState, type FormEvent } from "react";

import { ErrorState } from "@/components/error-state";
import { FormError } from "@/components/onboarding/fields";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import type { BarredField, OpenField, OpenGroup, Propagated } from "@/lib/api/types";
import { plural } from "@/lib/format";
import { useAnswerGroup, useOpenQuestions, useSplitQuestion } from "@/lib/queries/questions";
import { useAppSettings } from "@/lib/queries/settings";

type Result = { label: string; propagated: Propagated };

function display(answer: OpenField["answer"]) {
  return Array.isArray(answer) ? answer.join(", ") : answer;
}

function applicationHref(id: string) {
  return `/applications/${id}`;
}

export function QuestionsView() {
  const settings = useAppSettings();
  const questions = useOpenQuestions();
  // Kept here, not on the group's card: an answered group can drop out of the list.
  const [result, setResult] = useState<Result | null>(null);

  if (questions.isPending) return <Skeleton className="h-96 w-full" />;
  if (questions.isError) {
    return (
      <ErrorState
        title="Couldn’t load the open questions."
        error={questions.error}
        onRetry={questions.refetch}
      />
    );
  }

  const { groups, barred } = questions.data;
  const demo = settings.data?.demo ?? false;
  return (
    <div className="space-y-4">
      {result ? <AnswerResult result={result} /> : null}
      {groups.length === 0 && barred.length === 0 ? (
        <p role="status" className="text-muted-foreground rounded-lg border p-6 text-sm">
          No questions are waiting on you. Forms Teky couldn’t finish list their open questions
          here.
        </p>
      ) : null}
      {demo ? (
        <p role="status" className="text-muted-foreground text-sm">
          The demo can’t answer questions.
        </p>
      ) : null}
      {groups.map((group) => (
        <GroupCard key={group.id} group={group} demo={demo} onAnswered={setResult} />
      ))}
      {barred.length > 0 ? <Barred fields={barred} /> : null}
    </div>
  );
}

function AnswerResult({ result }: { result: Result }) {
  const { filled, skipped } = result.propagated;
  return (
    <section
      role="status"
      aria-label="Answer result"
      className="space-y-1 rounded-lg border border-emerald-500/40 bg-emerald-500/10 p-3 text-sm"
    >
      <p className="font-medium">{result.label}</p>
      <p>
        Answered on {plural(filled.length, "application")}
        {filled.length > 0 ? ": " : "."}
        {filled.map((f, i) => (
          <span key={`${f.application_id}${f.field_key}`}>
            {i > 0 ? ", " : null}
            <Link href={applicationHref(f.application_id)} className="underline underline-offset-3">
              {f.company}
            </Link>
          </span>
        ))}
      </p>
      {skipped.length > 0 ? (
        <div>
          <p>Not answered on {skipped.length}:</p>
          <ul className="list-disc pl-5">
            {skipped.map((s) => (
              <li key={`${s.application_id}${s.field_key}`}>
                <Link
                  href={applicationHref(s.application_id)}
                  className="underline underline-offset-3"
                >
                  {s.company}
                </Link>
                : {s.why}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </section>
  );
}

function GroupCard({
  group,
  demo,
  onAnswered,
}: {
  group: OpenGroup;
  demo: boolean;
  onAnswered: (result: Result) => void;
}) {
  const [value, setValue] = useState<string | string[]>(group.kind === "checkbox" ? [] : "");
  const answer = useAnswerGroup((propagated) => onAnswered({ label: group.label, propagated }));
  const ids = useId();
  const given = Array.isArray(value) ? value.length > 0 : value.trim() !== "";

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!given) return;
    answer.mutate({ group: group.id, value });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2 id={`${ids}-prompt`} className="leading-snug">
            {group.label}
          </h2>
        </CardTitle>
        <CardDescription>Asked on {plural(group.fields.length, "application")}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <ul className="divide-y rounded-lg border">
          {group.fields.map((field) => (
            <Member
              key={`${field.application_id}${field.field_key}`}
              group={group}
              field={field}
              disabled={demo || answer.isPending}
            />
          ))}
        </ul>
        <form onSubmit={submit} className="space-y-3">
          <Control group={group} value={value} onChange={setValue} labelledBy={ids} />
          <FormError error={answer.error} />
          <Button type="submit" size="sm" disabled={demo || !given || answer.isPending}>
            Answer all
          </Button>
        </form>
      </CardContent>
    </Card>
  );
}

function Member({
  group,
  field,
  disabled,
}: {
  group: OpenGroup;
  field: OpenField;
  disabled: boolean;
}) {
  const split = useSplitQuestion();
  const current = display(field.answer);
  const name = `${field.company}, ${field.job_title}`;
  // A split moves a wording, so it only separates something when another wording stays behind.
  const others = group.fields.filter((f) => f !== field);
  const splittable = others.some((f) => f.wording !== field.wording);
  const alongWith = [
    ...new Set(others.filter((f) => f.wording === field.wording).map((f) => f.company)),
  ];
  return (
    <li className="flex items-start gap-3 p-3 text-sm">
      <span className="min-w-0 flex-1 break-words">
        <Link
          href={applicationHref(field.application_id)}
          className="font-medium underline-offset-3 hover:underline"
        >
          {name}
        </Link>
        {field.label !== group.label ? (
          <span className="text-muted-foreground block">{field.label}</span>
        ) : null}
        <span className="text-muted-foreground block">
          {current ? `Now: ${current}` : "No answer yet"}
        </span>
      </span>
      {splittable ? (
        <span className="flex shrink-0 flex-col items-end gap-1">
          <Button
            type="button"
            size="sm"
            variant="outline"
            aria-label={`Not the same question: ${name}`}
            disabled={disabled || split.isPending}
            onClick={() =>
              split.mutate({
                group: group.id,
                applicationId: field.application_id,
                fieldKey: field.field_key,
              })
            }
          >
            Not the same question
          </Button>
          {alongWith.length > 0 ? (
            <span className="text-muted-foreground text-xs">Moves with {alongWith.join(", ")}</span>
          ) : null}
        </span>
      ) : null}
    </li>
  );
}

function Control({
  group,
  value,
  onChange,
  labelledBy,
}: {
  group: OpenGroup;
  value: string | string[];
  onChange: (value: string | string[]) => void;
  labelledBy: string;
}) {
  if (group.options.length > 0) {
    const several = group.kind === "checkbox";
    const picked = Array.isArray(value) ? value : [value];
    const toggle = (option: string) =>
      onChange(picked.includes(option) ? picked.filter((p) => p !== option) : [...picked, option]);
    return (
      <fieldset aria-labelledby={`${labelledBy}-prompt`}>
        <div className="flex flex-wrap gap-4">
          {group.options.map((option) => (
            <label key={option} className="flex items-center gap-2 text-sm">
              <input
                type={several ? "checkbox" : "radio"}
                name={`${labelledBy}-choice`}
                value={option}
                checked={picked.includes(option)}
                onChange={() => (several ? toggle(option) : onChange(option))}
                className="accent-primary size-4"
              />
              {option}
            </label>
          ))}
        </div>
      </fieldset>
    );
  }
  const text = Array.isArray(value) ? value.join(", ") : value;
  if (group.kind === "textarea") {
    return (
      <Textarea
        aria-labelledby={`${labelledBy}-prompt`}
        value={text}
        onChange={(event) => onChange(event.target.value)}
      />
    );
  }
  return (
    <Input
      aria-labelledby={`${labelledBy}-prompt`}
      value={text}
      onChange={(event) => onChange(event.target.value)}
    />
  );
}

function Barred({ fields }: { fields: BarredField[] }) {
  const headingId = useId();
  return (
    <section aria-labelledby={headingId} className="space-y-2 pt-2">
      <h2 id={headingId} className="font-medium">
        Answer these on their own form
      </h2>
      <p className="text-muted-foreground text-sm">
        Teky won’t copy an answer to these from one application to another.
      </p>
      <ul className="divide-y rounded-lg border">
        {fields.map((field) => (
          <li key={`${field.application_id}${field.field_key}`} className="p-3 text-sm">
            <span className="block">{field.label}</span>
            <span className="text-muted-foreground block">{field.reason}</span>
            <Link
              href={applicationHref(field.application_id)}
              className="underline underline-offset-3"
            >
              Answer it on {field.company}, {field.job_title}
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}
