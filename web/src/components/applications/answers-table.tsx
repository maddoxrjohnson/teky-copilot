import { TriangleAlertIcon } from "lucide-react";

import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { humanize } from "@/lib/format";
import { cn } from "@/lib/utils";

const LOW_CONFIDENCE = 0.6;

type Answer = { key: string; question: string; value: string; confidence: number | null };

/**
 * `answers` is free-form JSON. Each value is either the answer itself or an object such as
 * `{ question, value, confidence }`; both shapes are shown.
 */
export function normalizeAnswers(answers: Record<string, unknown>): Answer[] {
  return Object.entries(answers).map(([key, raw]) => {
    if (raw && typeof raw === "object" && !Array.isArray(raw)) {
      const field = raw as Record<string, unknown>;
      const value = "value" in field ? field.value : "answer" in field ? field.answer : raw;
      const question = field.question ?? field.label;
      return {
        key,
        question: typeof question === "string" ? question : humanize(key),
        value: display(value),
        confidence: typeof field.confidence === "number" ? field.confidence : null,
      };
    }
    return { key, question: humanize(key), value: display(raw), confidence: null };
  });
}

function display(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) return value.map(display).join(", ");
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

export function AnswersTable({ answers }: { answers: Record<string, unknown> }) {
  const rows = normalizeAnswers(answers);
  if (!rows.length) {
    return <p className="text-muted-foreground text-sm">No form answers prepared yet.</p>;
  }
  const hasConfidence = rows.some((row) => row.confidence !== null);

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead className="w-2/5">Question</TableHead>
          <TableHead>Answer</TableHead>
          {hasConfidence && <TableHead className="text-right">Confidence</TableHead>}
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map((row) => {
          const low = row.confidence !== null && row.confidence < LOW_CONFIDENCE;
          return (
            <TableRow
              key={row.key}
              data-low-confidence={low || undefined}
              className={cn(low && "bg-amber-500/10")}
            >
              <TableCell className="align-top font-medium whitespace-normal">
                {row.question}
              </TableCell>
              <TableCell className="align-top whitespace-pre-line">{row.value}</TableCell>
              {hasConfidence && (
                <TableCell className="text-right align-top tabular-nums">
                  {row.confidence === null ? (
                    "—"
                  ) : (
                    <span
                      className={cn(
                        "inline-flex items-center gap-1",
                        low && "font-medium text-amber-800 dark:text-amber-300",
                      )}
                    >
                      {low && <TriangleAlertIcon className="size-3.5" aria-hidden />}
                      {Math.round(row.confidence * 100)}%
                      {low && <span className="sr-only">, low confidence: check this answer</span>}
                    </span>
                  )}
                </TableCell>
              )}
            </TableRow>
          );
        })}
      </TableBody>
    </Table>
  );
}
