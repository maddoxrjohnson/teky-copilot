import type { FieldFill, FormAnswer, FormField, PreparedForm } from "@/lib/api/types";

// Matches the backend default; the settings endpoint says what is actually in force.
export const DEFAULT_MIN_CONFIDENCE = 0.75;
export const CHOICE_KINDS = new Set<FormField["kind"]>(["select", "radio", "checkbox", "combobox"]);

export type Row = {
  field: FormField;
  answer: FormAnswer | undefined;
  unansweredReason: string | undefined;
  issues: string[];
};

export function rowsOf(form: PreparedForm, minConfidence: number): Row[] {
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

export function display(value: FormAnswer["value"] | FieldFill["actual"] | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  if (Array.isArray(value)) return value.length ? value.join(", ") : "—";
  if (typeof value === "object") {
    const name = value.path.split(/[\\/]/).pop();
    const file = `${value.kind === "resume" ? "Resume" : "Cover letter"}: ${name}`;
    // A drafted letter is shown whole, so it can be read here before it is sent.
    return value.text ? `${file}\n\n${value.text}` : file;
  }
  return value;
}
