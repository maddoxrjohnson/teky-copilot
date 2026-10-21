"use client";

import { UndoIcon } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { Application, ApplicationStatus } from "@/lib/api/types";
import { useWithdrawApplication } from "@/lib/queries/applications";

// The statuses the API lets an application be withdrawn from.
const WITHDRAWABLE: ApplicationStatus[] = ["matched", "needs_human", "submitted"];

export function canWithdraw(application: Application) {
  return WITHDRAWABLE.includes(application.status);
}

export function WithdrawButton({ application }: { application: Application }) {
  const withdraw = useWithdrawApplication(application.id);
  const [confirming, setConfirming] = useState(false);
  const { title, company_name } = application.job;

  return (
    <>
      <Button variant="outline" size="sm" onClick={() => setConfirming(true)}>
        <UndoIcon aria-hidden />
        Withdraw
      </Button>
      <Dialog open={confirming} onOpenChange={setConfirming}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Withdraw this application?</DialogTitle>
            <DialogDescription>
              {title} at {company_name} is listed as withdrawn and stops counting in your stats. It
              never holds back applying to this role again. This only changes Teky; it doesn’t
              contact the company.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
            <Button
              onClick={() => {
                setConfirming(false);
                withdraw.mutate();
              }}
              disabled={withdraw.isPending}
            >
              Withdraw
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
