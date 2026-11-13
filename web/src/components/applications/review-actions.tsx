"use client";

import { CheckIcon, RefreshCwIcon, XIcon } from "lucide-react";
import { useRef, useState } from "react";
import { toast } from "sonner";

import { ConfirmDialog } from "@/components/confirm-dialog";
import { RejectDialog } from "@/components/review/reject-dialog";
import { Button } from "@/components/ui/button";
import type { Application } from "@/lib/api/types";
import { canTailor } from "@/lib/application-actions";
import { humanize } from "@/lib/format";
import { useTailorApplication } from "@/lib/queries/applications";
import { useResumeVersion } from "@/lib/queries/resume";
import { useAppSettings } from "@/lib/queries/settings";
import {
  useApproveReviewItem,
  usePendingReviewItemFor,
  useRejectReviewItem,
} from "@/lib/queries/review-items";

export function ReviewActions({ application, title }: { application: Application; title: string }) {
  const pending = usePendingReviewItemFor(application.id);
  const approve = useApproveReviewItem();
  const reject = useRejectReviewItem();
  const tailor = useTailorApplication();
  const settings = useAppSettings();
  const version = useResumeVersion(application.resume_version_id);
  const resume = version.data?.original ? "your own resume" : "the tailored resume";
  const [confirming, setConfirming] = useState(false);
  const [forReal, setForReal] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const container = useRef<HTMLDivElement>(null);
  const decided = useRef(false);

  const { item } = pending;
  const deciding = approve.isPending ? "Approving…" : reject.isPending ? "Rejecting…" : null;
  const canApprove = item !== undefined && application.resume_version_id !== null && !deciding;
  // Dry run holds every ATS submit back; this lets one approval through on its own.
  const canGoLive = application.channel === "ats" && settings.data?.apply_dry_run === true;
  const live = canGoLive && forReal;

  // After a decision the trigger is disabled, so Radix's default focus return would drop to
  // <body>; keep keyboard users anchored on this group instead.
  function keepFocusHere(event: Event) {
    if (!decided.current) return;
    decided.current = false;
    event.preventDefault();
    container.current?.focus();
  }

  return (
    <div
      ref={container}
      tabIndex={-1}
      className="focus-visible:ring-ring/50 flex flex-col items-start gap-2 rounded-md outline-none focus-visible:ring-3 sm:items-end"
    >
      <div className="flex flex-wrap gap-2">
        <Button
          variant="outline"
          onClick={() => tailor.mutate(application.id)}
          disabled={!canTailor(application) || tailor.isPending}
        >
          <RefreshCwIcon aria-hidden className={tailor.isPending ? "animate-spin" : undefined} />
          Re-tailor
        </Button>
        <Button
          variant="outline"
          onClick={() => setRejecting(true)}
          disabled={!item || deciding !== null}
        >
          <XIcon aria-hidden />
          Reject
        </Button>
        <Button
          onClick={() => {
            setForReal(false);
            setConfirming(true);
          }}
          disabled={!canApprove}
        >
          <CheckIcon aria-hidden />
          Approve
        </Button>
      </div>
      <p role="status" className="text-muted-foreground text-xs empty:hidden">
        {deciding ??
          (pending.isSuccess && !item
            ? `Nothing waiting on you: this application is ${humanize(application.status)}.`
            : item && !application.resume_version_id
              ? "Needs a tailored resume before approval."
              : null)}
      </p>

      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        onCloseAutoFocus={keepFocusHere}
        title="Approve this application?"
        description={
          application.channel === "copilot"
            ? `This moves ${title} to the copilot queue. The extension fills in the answers shown here, and you submit it yourself.`
            : settings.data?.apply_dry_run === false || live
              ? `This clears ${title} to be submitted through the employer’s ATS, with ${resume} and answers shown here.`
              : `Teky fills in ${title} on the employer’s ATS with ${resume} and answers shown here, then stops before submitting (dry run).`
        }
        confirmLabel={live ? "Approve and submit" : "Approve"}
        pending={approve.isPending}
        onConfirm={() => {
          if (!item) return;
          decided.current = true;
          approve.mutate(
            { id: item.id, submitForReal: live },
            {
              onSuccess: () =>
                toast.success(live ? "Approved: submitting for real" : "Application approved"),
            },
          );
        }}
      >
        {canGoLive && (
          <label className="flex items-start gap-2 rounded-md border p-3 text-sm">
            <input
              type="checkbox"
              checked={forReal}
              onChange={(event) => setForReal(event.target.checked)}
              className="accent-primary mt-0.5 size-4"
            />
            <span>
              <span className="font-medium">Submit this one for real</span>
              <span className="text-muted-foreground block text-xs">
                Dry run stays on for every other application. A submitted application can’t be taken
                back.
              </span>
            </span>
          </label>
        )}
      </ConfirmDialog>

      <RejectDialog
        open={rejecting}
        onOpenChange={setRejecting}
        onCloseAutoFocus={keepFocusHere}
        subject="this application"
        onReject={(notes) => {
          if (!item) return;
          decided.current = true;
          reject.mutate(
            { id: item.id, notes },
            { onSuccess: () => toast.success("Application rejected") },
          );
        }}
      />
    </div>
  );
}
