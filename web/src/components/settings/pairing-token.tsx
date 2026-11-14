"use client";

import { CopyIcon } from "lucide-react";
import { useId } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import type { CopilotPairingCreated } from "@/lib/api/types";

function CopyField({ label, value, copied }: { label: string; value: string; copied: string }) {
  const id = useId();

  async function copy() {
    try {
      await navigator.clipboard.writeText(value);
      toast.success(copied);
    } catch {
      toast.error(`Couldn’t copy; select the ${label.toLowerCase()} and copy it yourself`);
    }
  }

  return (
    <div className="space-y-2">
      <Label htmlFor={id}>{label}</Label>
      <div className="flex gap-2">
        <Input
          id={id}
          readOnly
          value={value}
          className="font-mono"
          onFocus={(event) => event.currentTarget.select()}
        />
        <Button
          type="button"
          variant="outline"
          onClick={copy}
          aria-label={`Copy ${label.toLowerCase()}`}
        >
          <CopyIcon aria-hidden />
          Copy
        </Button>
      </div>
    </div>
  );
}

/** A new pairing's connection code and token, shown this once. */
export function PairingToken({
  pairing,
  onDone,
}: {
  pairing: CopilotPairingCreated;
  onDone: () => void;
}) {
  return (
    <div role="status" className="space-y-2 rounded-lg border border-sky-500/40 p-3">
      <CopyField
        label="Connection code"
        value={pairing.connection_code}
        copied="Connection code copied"
      />
      <p className="text-muted-foreground text-xs">
        Paste it into the Connection code box in the extension’s settings. Teky only keeps a hash of
        the token inside it, so this is the only time it’s shown.
      </p>
      <details className="text-sm">
        <summary className="text-muted-foreground cursor-pointer text-xs">Advanced</summary>
        <div className="mt-2 space-y-2">
          <CopyField label="Pairing token" value={pairing.token} copied="Token copied" />
          <p className="text-muted-foreground text-xs">
            To pair by hand instead, enter Teky’s address and this token in the extension.
          </p>
        </div>
      </details>
      <Button type="button" size="sm" variant="ghost" onClick={onDone}>
        Done
      </Button>
    </div>
  );
}
