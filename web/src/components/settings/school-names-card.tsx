"use client";

import { useId, useState, type FormEvent } from "react";

import { ApiError } from "@/lib/api/client";
import { ErrorState } from "@/components/error-state";
import { FormError } from "@/components/onboarding/fields";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { useAppSettings, useSaveSchoolNames, useSchoolNames } from "@/lib/queries/settings";

const MAX_NAMES = 10;
const MAX_LENGTH = 120;

export function SchoolNamesCard() {
  const names = useSchoolNames();
  if (names.isPending) return <Skeleton className="h-40 w-full" />;
  // Before onboarding there's no profile; the answers page already says to save details first.
  if (names.error instanceof ApiError && names.error.code === "profile_missing") return null;
  if (names.isError) {
    return (
      <ErrorState title="Couldn’t load your school." error={names.error} onRetry={names.refetch} />
    );
  }
  // Keyed by school, so a resume edit resets the rows instead of carrying them to the new one.
  return (
    <Editor
      key={names.data.school ?? ""}
      school={names.data.school}
      saved={names.data.other_names}
    />
  );
}

function Editor({ school, saved }: { school: string | null; saved: string[] }) {
  const [rows, setRows] = useState<string[]>(saved);
  const [done, setDone] = useState(false);
  const save = useSaveSchoolNames();
  const settings = useAppSettings();
  const ids = useId();
  const demo = settings.data?.demo ?? false;

  function edit(next: string[]) {
    setRows(next);
    setDone(false);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (school === null) return;
    const other_names = rows.map((row) => row.trim()).filter(Boolean);
    save.mutate(
      { school, other_names },
      { onSuccess: (out) => (setRows(out.other_names), setDone(true)) },
    );
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2 id={`${ids}-title`}>Your school’s other names</h2>
        </CardTitle>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} aria-labelledby={`${ids}-title`} className="space-y-3">
          <p className="text-sm">
            <span className="text-muted-foreground">School: </span>
            {school ?? "Not set. Add your school to your resume first."}
          </p>
          <p className="text-muted-foreground text-sm">
            Education sections that list your school under another name pick it only when the name
            matches exactly.
          </p>
          {rows.length > 0 ? (
            <ul className="space-y-2">
              {rows.map((row, index) => (
                <li key={index} className="flex gap-2">
                  <Input
                    aria-label={`Other name ${index + 1}`}
                    value={row}
                    maxLength={MAX_LENGTH}
                    onChange={(event) =>
                      edit(rows.map((r, i) => (i === index ? event.target.value : r)))
                    }
                  />
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    aria-label={`Remove other name ${index + 1}`}
                    onClick={() => edit(rows.filter((_, i) => i !== index))}
                  >
                    Remove
                  </Button>
                </li>
              ))}
            </ul>
          ) : null}
          <FormError error={save.error} />
          {demo ? (
            <p role="status" className="text-muted-foreground text-sm">
              The demo can’t save changes.
            </p>
          ) : null}
          <div className="flex flex-wrap items-center gap-2">
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={rows.length >= MAX_NAMES}
              onClick={() => edit([...rows, ""])}
            >
              Add a name
            </Button>
            <Button type="submit" size="sm" disabled={demo || save.isPending || school === null}>
              Save
            </Button>
            {done ? (
              <span role="status" className="text-muted-foreground text-sm">
                Saved
              </span>
            ) : null}
          </div>
        </form>
      </CardContent>
    </Card>
  );
}
