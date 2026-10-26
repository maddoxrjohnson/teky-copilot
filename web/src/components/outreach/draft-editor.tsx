"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type { OutreachDraft } from "@/lib/api/types";
import { NOTE_LIMIT } from "@/lib/queries/copilot";
import { useEditOutreachDraft } from "@/lib/queries/outreach-drafts";
import { useAppSettings } from "@/lib/queries/settings";

import { addressMoved } from "./draft-rules";

// What the drafting check holds an email to.
const EMAIL_WORDS = 150;

export function DraftEditor({ draft }: { draft: OutreachDraft }) {
  const [subject, setSubject] = useState(draft.subject ?? "");
  const [body, setBody] = useState(draft.body);
  const edit = useEditOutreachDraft(draft.id);
  // A follow-up keeps the thread's subject, or Gmail would start a new thread.
  const fixedSubject = draft.kind === "follow_up_email";
  const moved = addressMoved(draft);
  const changed = subject !== (draft.subject ?? "") || body !== draft.body || moved;

  return (
    <form
      className="space-y-3"
      onSubmit={(event) => {
        event.preventDefault();
        edit.mutate({
          ...(subject !== (draft.subject ?? "") && { subject }),
          ...(body !== draft.body && { body }),
          // An unchanged body still saves, which picks up the contact's new address.
          ...(moved && body === draft.body && { body }),
        });
      }}
    >
      {draft.channel === "email" && (
        <div className="space-y-1">
          <Label htmlFor={`subject-${draft.id}`}>Subject</Label>
          <Input
            id={`subject-${draft.id}`}
            value={subject}
            maxLength={500}
            readOnly={fixedSubject}
            onChange={(event) => setSubject(event.target.value)}
          />
          {fixedSubject && (
            <p className="text-muted-foreground text-xs">
              A follow-up keeps the first email’s subject so it stays in the same thread.
            </p>
          )}
        </div>
      )}
      <div className="space-y-1">
        <Label htmlFor={`body-${draft.id}`}>Body</Label>
        <Textarea
          id={`body-${draft.id}`}
          value={body}
          rows={10}
          onChange={(event) => setBody(event.target.value)}
          className="leading-relaxed"
        />
        <Length draft={draft} body={body} />
      </div>
      <div className="flex justify-end gap-2">
        {changed && (
          <Button
            type="button"
            variant="ghost"
            onClick={() => {
              setSubject(draft.subject ?? "");
              setBody(draft.body);
            }}
          >
            Undo changes
          </Button>
        )}
        <Button
          type="submit"
          variant="outline"
          disabled={!changed || !body.trim() || edit.isPending}
        >
          {edit.isPending ? "Saving…" : "Save and recheck"}
        </Button>
      </div>
    </form>
  );
}

function wordCount(text: string) {
  return text.split(/\s+/).filter(Boolean).length;
}

/** Live length against the limit the check holds this kind of message to. */
export function Length({ draft, body }: { draft: OutreachDraft; body: string }) {
  const settings = useAppSettings();
  let text: string;
  let over: boolean;
  if (draft.kind === "linkedin_connection_note") {
    // The same limit the backend check uses: the preference, which may be under LinkedIn's.
    const limit = Math.min(
      settings.data?.outreach?.connection_note_chars ?? NOTE_LIMIT,
      NOTE_LIMIT,
    );
    over = body.length > limit;
    text = `${body.length}/${limit} characters`;
    if (over) text += " · too long for a connection note";
  } else if (draft.channel === "linkedin") {
    over = body.length > NOTE_LIMIT;
    text = `${body.length}/${NOTE_LIMIT} characters`;
    if (over) text += " · too long for a connection note, but fine as a message";
  } else {
    const words = wordCount(body);
    over = words > EMAIL_WORDS;
    text = `${words}/${EMAIL_WORDS} words · ${body.length} characters`;
    if (over) text += " · too long for a cold email";
  }
  return (
    <p
      aria-live="polite"
      className={
        over
          ? "mt-1 text-xs text-amber-800 dark:text-amber-300"
          : "text-muted-foreground mt-1 text-xs"
      }
    >
      {text}
    </p>
  );
}
