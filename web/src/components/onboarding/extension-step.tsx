"use client";

import { CheckIcon, PlugIcon } from "lucide-react";
import { useState } from "react";

import { InstallExtension } from "@/components/settings/install-extension";
import { PairingToken } from "@/components/settings/pairing-token";
import { Button } from "@/components/ui/button";
import type { CopilotPairingCreated } from "@/lib/api/types";
import { useCreatePairing } from "@/lib/queries/copilot";
import { useOnboarding } from "@/lib/queries/onboarding";

import { SkipActions } from "./fields";

export function ExtensionStep({ onNext, onBack }: { onNext: () => void; onBack: () => void }) {
  const onboarding = useOnboarding();
  const create = useCreatePairing();
  const [created, setCreated] = useState<CopilotPairingCreated | null>(null);
  const paired = Boolean(onboarding.data?.extension);

  return (
    <div className="space-y-4 text-sm">
      <p>
        The Teky extension fills in job applications for you in your own Chrome, so you can check
        each one before you send it. To set it up, install the Teky extension in Chrome, then pair
        it here: Teky gives you a one-time code to paste into the extension’s settings.
      </p>

      <InstallExtension />

      {paired ? (
        <p className="flex items-center gap-2 font-medium">
          <CheckIcon aria-hidden className="size-4 text-emerald-600" />
          Paired
        </p>
      ) : null}

      {created ? (
        <PairingToken pairing={created} onDone={() => setCreated(null)} />
      ) : (
        <Button
          type="button"
          variant={paired ? "outline" : "default"}
          disabled={create.isPending}
          onClick={() => create.mutate(null, { onSuccess: setCreated })}
        >
          <PlugIcon aria-hidden />
          {create.isPending ? "Pairing…" : paired ? "Pair another browser" : "Pair the extension"}
        </Button>
      )}

      <SkipActions done={paired} onBack={onBack} onNext={onNext} />
    </div>
  );
}
