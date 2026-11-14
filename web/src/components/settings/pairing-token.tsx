"use client";

import { CopyIcon } from "lucide-react";
import { useId } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import type { CopilotPairingCreated } from "@/lib/api/types";

/** A new pairing's token, shown this once. */
export function PairingToken({
  pairing,
  onDone,
}: {
  pairing: CopilotPairingCreated;
  onDone: () => void;
}) {
  const tokenId = useId();

  async function copy() {
    try {
      await navigator.clipboard.writeText(pairing.token);
      toast.success("Token copied");
    } catch {
      toast.error("Couldn’t copy; select the token and copy it yourself");
    }
  }

  return (
    <div role="status" className="space-y-2 rounded-lg border border-sky-500/40 p-3">
      <Label htmlFor={tokenId}>Pairing token</Label>
      <div className="flex gap-2">
        <Input
          id={tokenId}
          readOnly
          value={pairing.token}
          className="font-mono"
          onFocus={(event) => event.currentTarget.select()}
        />
        <Button type="button" variant="outline" onClick={copy}>
          <CopyIcon aria-hidden />
          Copy
        </Button>
      </div>
      <p className="text-muted-foreground text-xs">
        Paste it into the extension’s settings. Teky only keeps a hash of it, so this is the only
        time it’s shown.
      </p>
      <Button type="button" size="sm" variant="ghost" onClick={onDone}>
        Done
      </Button>
    </div>
  );
}
