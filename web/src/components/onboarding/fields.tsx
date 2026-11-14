"use client";

import { type ReactNode, useId } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";

export function FieldError({ id, children }: { id: string; children?: string }) {
  if (!children) return null;
  return (
    <p id={id} role="alert" className="text-destructive text-xs">
      {children}
    </p>
  );
}

export function TextField({
  label,
  value,
  onChange,
  error,
  hint,
  type = "text",
  required = false,
  autoComplete,
  inputMode,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  error?: string;
  hint?: string;
  type?: "text" | "email" | "tel" | "url" | "date" | "number";
  required?: boolean;
  autoComplete?: string;
  inputMode?: "numeric";
}) {
  const id = useId();
  const described = [hint && `${id}-hint`, error && `${id}-error`].filter(Boolean).join(" ");
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        type={type}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        required={required}
        autoComplete={autoComplete}
        inputMode={inputMode}
        min={type === "number" ? 0 : undefined}
        aria-invalid={error ? true : undefined}
        aria-describedby={described || undefined}
      />
      {hint ? (
        <p id={`${id}-hint`} className="text-muted-foreground text-xs">
          {hint}
        </p>
      ) : null}
      <FieldError id={`${id}-error`}>{error}</FieldError>
    </div>
  );
}

/** A yes/no question with neither answer picked until the person picks one. */
export function YesNo({
  legend,
  value,
  onChange,
  error,
}: {
  legend: string;
  value: boolean | null;
  onChange: (value: boolean) => void;
  error?: string;
}) {
  const name = useId();
  return (
    <fieldset
      className="space-y-1.5"
      aria-invalid={error ? true : undefined}
      aria-describedby={error ? `${name}-error` : undefined}
    >
      <legend className="text-sm font-medium">{legend}</legend>
      <div className="flex gap-4">
        {[true, false].map((option) => (
          <label key={String(option)} className="flex items-center gap-2 text-sm">
            <input
              type="radio"
              name={name}
              checked={value === option}
              onChange={() => onChange(option)}
              className="accent-primary size-4"
            />
            {option ? "Yes" : "No"}
          </label>
        ))}
      </div>
      <FieldError id={`${name}-error`}>{error}</FieldError>
    </fieldset>
  );
}

export function FormError({ error }: { error: Error | null }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-destructive text-sm">
      {error.message}
    </p>
  );
}

/** Back and Next for a step's form; Next submits it, so the step saves before moving on. */
export function StepActions({
  onBack,
  pending = false,
  nextDisabled = false,
  children,
}: {
  onBack?: () => void;
  pending?: boolean;
  nextDisabled?: boolean;
  children?: ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2 border-t pt-4">
      {onBack ? (
        <Button type="button" variant="outline" onClick={onBack} disabled={pending}>
          Back
        </Button>
      ) : null}
      <Button type="submit" disabled={pending || nextDisabled}>
        {pending ? "Saving…" : "Next"}
      </Button>
      {children}
    </div>
  );
}

/** For a step with nothing to save: Next once it's done, otherwise a way past it. */
export function SkipActions({
  done,
  onBack,
  onNext,
}: {
  done: boolean;
  onBack: () => void;
  onNext: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-2 border-t pt-4">
      <Button type="button" variant="outline" onClick={onBack}>
        Back
      </Button>
      <Button type="button" variant={done ? "default" : "outline"} onClick={onNext}>
        {done ? "Next" : "Skip for now"}
      </Button>
    </div>
  );
}
