"use client";

import { CheckIcon, DownloadIcon, PlugIcon } from "lucide-react";
import { useState } from "react";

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

      <a
        href="/teky-copilot.zip"
        download
        className="inline-flex items-center gap-2 font-medium underline underline-offset-4"
      >
        <DownloadIcon aria-hidden className="size-4" />
        Download the extension
      </a>
      <ol className="list-decimal space-y-1 pl-5" aria-label="Install steps">
        <li>Open the downloaded file and choose Extract all, so you get a normal folder.</li>
        <li>
          In Chrome, type <span className="font-mono">chrome://extensions</span> into the address
          bar and press Enter.
        </li>
        <li>Turn on Developer mode, in the top right corner.</li>
        <li>Click Load unpacked and pick the folder you extracted.</li>
        <li>
          Come back here, click Pair the extension, and paste the connection code into the
          extension’s Connection code box.
        </li>
      </ol>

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
