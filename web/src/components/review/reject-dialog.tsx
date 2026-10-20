"use client";

import { useId, useState, type FormEvent } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";

/** Rejecting always needs a reason: it is what Teky learns from. */
export function RejectDialog({
  open,
  onOpenChange,
  subject,
  onReject,
  onCloseAutoFocus,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  subject: string;
  onReject: (notes: string) => void;
  onCloseAutoFocus?: (event: Event) => void;
}) {
  const [notes, setNotes] = useState("");
  const fieldId = useId();
  const trimmed = notes.trim();

  // One dialog serves many items, so a note typed and cancelled must not carry over to the next.
  function changeOpen(next: boolean) {
    if (!next) setNotes("");
    onOpenChange(next);
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (!trimmed) return;
    onReject(trimmed);
    changeOpen(false);
  }

  return (
    <Dialog open={open} onOpenChange={changeOpen}>
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        <form onSubmit={submit} className="grid gap-4">
          <DialogHeader>
            <DialogTitle>Reject {subject}?</DialogTitle>
            <DialogDescription>
              Nothing is sent. The note is kept with the decision.
            </DialogDescription>
          </DialogHeader>
          <div className="grid gap-2">
            <Label htmlFor={fieldId}>Why are you rejecting it?</Label>
            <Textarea
              id={fieldId}
              value={notes}
              onChange={(event) => setNotes(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) submit(event);
              }}
              placeholder="e.g. Role needs 5+ years of Go"
              required
              autoFocus
              rows={3}
            />
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => changeOpen(false)}>
              Cancel
            </Button>
            <Button type="submit" variant="destructive" disabled={!trimmed}>
              Reject
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
