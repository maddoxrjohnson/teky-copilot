"use client";

import { useId, useState } from "react";

import type { Decision, RoleProgress } from "@/components/resume/build-progress";
import { FactText } from "@/components/resume/fact-text";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api/client";
import type { MasterResume, RoleAnswer } from "@/lib/api/types";
import type { useRoleBullets, useRoleQuestions } from "@/lib/queries/resume";
import { cn } from "@/lib/utils";

type Role = MasterResume["experience"][number];
export type SaveError = { roleId: string; message: string };

// The backend's limits on one request; past them it refuses the whole thing.
const MAX_ANSWERS = 20;
const MAX_CHARS = 10_000;
const MAX_ANSWER_CHARS = 2000;
const MAX_QUESTION_CHARS = 500;

export function RoleBuilder({
  role,
  progress,
  onChange,
  questions,
  bullets,
  busy,
  saving,
  saveError,
  onAdd,
}: {
  role: Role;
  progress: RoleProgress;
  onChange: (change: (role: RoleProgress) => RoleProgress) => void;
  questions: ReturnType<typeof useRoleQuestions>;
  bullets: ReturnType<typeof useRoleBullets>;
  busy: boolean;
  saving: boolean;
  saveError: string | null;
  onAdd: (texts: string[]) => void;
}) {
  const baseId = useId();
  const [editing, setEditing] = useState<number | null>(null);

  const answered = progress.answers
    .map(({ question, answer }) => ({ question, answer: answer.trim() }))
    .filter(({ answer }) => answer);
  const limit = limitProblem(answered);
  const asking = questions.isPending && questions.variables.roleId === role.id;
  const drafting = bullets.isPending && bullets.variables.roleId === role.id;
  const askError = questions.isError && questions.variables.roleId === role.id && questions.error;
  const draftError = bullets.isError && bullets.variables.roleId === role.id && bullets.error;
  const kept = (progress.proposals ?? [])
    .filter((proposal) => proposal.decision === "keep")
    .map((proposal) => proposal.text.trim())
    .filter(Boolean);

  // What comes back is stored by the hooks' own onSuccess (see resume-builder.tsx).
  function ask() {
    questions.mutate({ roleId: role.id, answers: answered });
  }

  function draft() {
    setEditing(null);
    bullets.mutate({ roleId: role.id, answers: answered });
  }

  function setAnswer(index: number, answer: string) {
    onChange((current) => ({
      ...current,
      answers: current.answers.map((item, i) => (i === index ? { ...item, answer } : item)),
    }));
  }

  function setProposal(index: number, change: { text?: string; decision?: Decision }) {
    onChange((current) => ({
      ...current,
      proposals: (current.proposals ?? []).map((proposal, i) =>
        i === index ? { ...proposal, ...change } : proposal,
      ),
    }));
  }

  return (
    <div className="space-y-6">
      <header className="space-y-1">
        <h2 className="text-lg font-semibold">{role.role}</h2>
        <p className="text-muted-foreground text-sm">
          {[role.org, role.location].filter(Boolean).join(" · ")}
        </p>
        <p className="text-muted-foreground text-xs tabular-nums">
          {role.start} – {role.end}
        </p>
      </header>

      <section aria-labelledby={`${baseId}-now`} className="space-y-2">
        <h3 id={`${baseId}-now`} className="text-sm font-medium">
          On your resume now
        </h3>
        <ul className="text-muted-foreground list-disc space-y-1 pl-5 text-sm">
          {role.bullets.map((fact) => (
            <li key={fact.id}>
              <FactText text={fact.text} />
            </li>
          ))}
        </ul>
      </section>

      <section aria-labelledby={`${baseId}-questions`} className="space-y-4">
        <h3 id={`${baseId}-questions`} className="text-sm font-medium">
          Questions about this job
        </h3>
        {progress.answers.length === 0 ? (
          <>
            <p className="text-muted-foreground text-sm">
              Teky asks a few questions about what you did here. Your answers become new bullets, in
              your words, and you choose which ones go on the resume.
            </p>
            <Button disabled={busy} onClick={ask}>
              Get questions
            </Button>
          </>
        ) : (
          <>
            <p className="text-muted-foreground text-sm">
              Answer the ones you can, with numbers, tools and who it helped where you know them.
              Leave the rest empty; Teky only uses what you write.
            </p>
            <ol className="space-y-4">
              {progress.answers.map((item, index) => (
                <li key={item.question} className="space-y-1.5">
                  <Label htmlFor={`${baseId}-q${index}`}>{item.question}</Label>
                  <Textarea
                    id={`${baseId}-q${index}`}
                    value={item.answer}
                    maxLength={MAX_ANSWER_CHARS}
                    disabled={busy}
                    aria-describedby={
                      item.answer.length >= MAX_ANSWER_CHARS - 200
                        ? `${baseId}-q${index}-count`
                        : undefined
                    }
                    onChange={(event) => setAnswer(index, event.target.value)}
                  />
                  {item.answer.length >= MAX_ANSWER_CHARS - 200 && (
                    <p id={`${baseId}-q${index}-count`} className="text-muted-foreground text-xs">
                      {item.answer.length.toLocaleString("en-US")} of{" "}
                      {MAX_ANSWER_CHARS.toLocaleString("en-US")} characters
                    </p>
                  )}
                </li>
              ))}
            </ol>
            {progress.nothingMore && (
              <p role="status" className="text-sm">
                Nothing more to ask, draft bullets now.
              </p>
            )}
            {limit && (
              <p role="alert" className="text-destructive text-sm">
                {limit}
              </p>
            )}
            <div className="flex flex-wrap gap-2">
              <Button
                variant="outline"
                disabled={busy || answered.length === 0 || limit !== null}
                onClick={ask}
              >
                Ask follow-up questions
              </Button>
              <Button disabled={busy || answered.length === 0 || limit !== null} onClick={draft}>
                {progress.proposals ? "Draft again" : "Draft bullets"}
              </Button>
            </div>
          </>
        )}
        {(asking || drafting) && (
          <p role="status" className="bg-muted/50 rounded-lg border px-3 py-2 text-sm">
            {asking
              ? "Teky is thinking of questions."
              : "Teky is drafting bullets from your answers."}{" "}
            This can take up to a minute.
          </p>
        )}
        {askError && <Problem error={askError} />}
        {draftError && <Problem error={draftError} />}
      </section>

      {progress.proposals && (
        <section aria-labelledby={`${baseId}-drafts`} className="space-y-4">
          <h3 id={`${baseId}-drafts`} className="text-sm font-medium">
            Drafted bullets
          </h3>
          <p className="text-muted-foreground text-sm">
            Keep the ones that are right, edit any that are close, and drop the rest. Nothing is
            added to your resume until you press the button below.
          </p>
          {progress.proposals.length === 0 && (
            <p className="text-sm">
              Teky couldn’t draft anything it could back up from your answers.
            </p>
          )}
          <ol className="space-y-3">
            {progress.proposals.map((proposal, index) => {
              const label = `Draft ${index + 1}`;
              const isEditing = editing === index;
              return (
                <li key={index} aria-label={label} className="space-y-2 rounded-lg border p-3">
                  {isEditing ? (
                    <Textarea
                      aria-label={label}
                      value={proposal.text}
                      onChange={(event) => setProposal(index, { text: event.target.value })}
                    />
                  ) : (
                    <p
                      className={cn(
                        "text-sm",
                        proposal.decision === "drop" && "text-muted-foreground line-through",
                      )}
                    >
                      <FactText text={proposal.text} />
                    </p>
                  )}
                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      size="sm"
                      variant={proposal.decision === "keep" && !isEditing ? "default" : "outline"}
                      aria-pressed={proposal.decision === "keep"}
                      disabled={saving}
                      onClick={() => {
                        setEditing(null);
                        setProposal(index, { decision: "keep" });
                      }}
                    >
                      Keep
                    </Button>
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={saving}
                      onClick={() => {
                        setEditing(isEditing ? null : index);
                        setProposal(index, { decision: "keep" });
                      }}
                    >
                      {isEditing ? "Done editing" : "Edit"}
                    </Button>
                    <Button
                      size="sm"
                      variant={proposal.decision === "drop" ? "default" : "outline"}
                      aria-pressed={proposal.decision === "drop"}
                      disabled={saving}
                      onClick={() => {
                        setEditing(null);
                        setProposal(index, { decision: "drop" });
                      }}
                    >
                      Drop
                    </Button>
                    {proposal.decision === "keep" && !proposal.text.trim() && (
                      <span className="text-muted-foreground text-xs">
                        Empty, so it won’t be added.
                      </span>
                    )}
                  </div>
                </li>
              );
            })}
          </ol>

          {progress.dropped.length > 0 && (
            <details className="text-sm">
              <summary className="cursor-pointer">
                Teky left out {progress.dropped.length}{" "}
                {progress.dropped.length === 1 ? "draft" : "drafts"} because it couldn’t trace
                {progress.dropped.length === 1 ? " it" : " them"} to your answers
              </summary>
              <ul className="mt-2 space-y-2 pl-4">
                {progress.dropped.map((item, index) => (
                  <li key={index}>
                    <p>{item.text}</p>
                    <p className="text-muted-foreground text-xs">Why: {item.reason}</p>
                  </li>
                ))}
              </ul>
            </details>
          )}

          {saveError && (
            <p role="alert" className="text-destructive text-sm">
              {saveError}
            </p>
          )}
          <Button disabled={busy || kept.length === 0} onClick={() => onAdd(kept)}>
            {saving
              ? "Adding…"
              : kept.length === 0
                ? "Add bullets to this job"
                : `Add ${kept.length} ${kept.length === 1 ? "bullet" : "bullets"} to this job`}
          </Button>
        </section>
      )}
    </div>
  );
}

function limitProblem(answered: RoleAnswer[]) {
  if (answered.length > MAX_ANSWERS) {
    return `Teky can read up to ${MAX_ANSWERS} answers at once and you have ${answered.length}. Clear the ones that matter least.`;
  }
  if (answered.some((item) => item.answer.length > MAX_ANSWER_CHARS)) {
    return `An answer can be up to ${MAX_ANSWER_CHARS.toLocaleString("en-US")} characters. Shorten the long one.`;
  }
  if (answered.some((item) => item.question.length > MAX_QUESTION_CHARS)) {
    return "One of the questions is too long for Teky to take back. Clear its answer to leave it out.";
  }
  const chars = answered.reduce((sum, item) => sum + item.question.length + item.answer.length, 0);
  if (chars > MAX_CHARS) {
    return `Your answers and their questions come to ${chars.toLocaleString("en-US")} characters, and Teky can read up to ${MAX_CHARS.toLocaleString("en-US")} at once. Shorten a few answers.`;
  }
  return null;
}

function Problem({ error }: { error: Error }) {
  return (
    <p role="alert" className="text-destructive text-sm">
      {problemMessage(error)}
    </p>
  );
}

function problemMessage(error: Error) {
  if (error instanceof ApiError) {
    if (error.code === "llm_not_configured") {
      return "Teky’s model isn’t set up yet, so it can’t ask questions or draft bullets. Whoever set up Teky needs to add it first.";
    }
    if (error.code === "llm_unavailable") {
      return "Teky couldn’t get an answer just now. Try again in a minute.";
    }
    if (error.status === 404) {
      return "This job isn’t on your saved resume any more. Reload the page to see what’s there.";
    }
  }
  return `Something went wrong: ${error.message}`;
}
