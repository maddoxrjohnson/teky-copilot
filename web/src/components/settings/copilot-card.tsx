"use client";

import { CopyIcon, PlugIcon } from "lucide-react";
import { useId, useState, type FormEvent } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import type { CopilotPairing, CopilotPairingCreated } from "@/lib/api/types";
import { timeAgo } from "@/lib/format";
import { useCopilotPairings, useCreatePairing, useRevokePairing } from "@/lib/queries/copilot";

export function CopilotCard() {
  const pairings = useCopilotPairings();
  const create = useCreatePairing();
  const [label, setLabel] = useState("");
  const [created, setCreated] = useState<CopilotPairingCreated | null>(null);
  const labelId = useId();

  function pair(event: FormEvent) {
    event.preventDefault();
    create.mutate(label.trim() || null, {
      onSuccess: (pairing) => {
        setCreated(pairing);
        setLabel("");
      },
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Copilot extension</h2>
        </CardTitle>
        <CardDescription>
          The browser extension fills LinkedIn, Handshake and Indeed forms you open yourself, from
          approved applications. It needs a pairing token to talk to Teky.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <form onSubmit={pair} className="flex flex-wrap items-end gap-2">
          <div className="min-w-48 flex-1 space-y-1">
            <Label htmlFor={labelId}>Label</Label>
            <Input
              id={labelId}
              value={label}
              maxLength={100}
              placeholder="Laptop Chrome"
              onChange={(event) => setLabel(event.target.value)}
            />
          </div>
          <Button type="submit" disabled={create.isPending}>
            <PlugIcon aria-hidden />
            {create.isPending ? "Pairing…" : "Pair the extension"}
          </Button>
        </form>

        {created && <NewToken pairing={created} onDone={() => setCreated(null)} />}

        {pairings.isPending ? (
          <div className="space-y-2" aria-busy="true" aria-label="Loading">
            <Skeleton className="h-4 w-1/2" />
            <Skeleton className="h-4 w-1/3" />
          </div>
        ) : pairings.isError ? (
          <ErrorState
            title="Couldn’t load pairings."
            error={pairings.error}
            onRetry={pairings.refetch}
          />
        ) : pairings.data.length === 0 ? (
          <p className="text-muted-foreground text-sm">No browser is paired yet.</p>
        ) : (
          <ul aria-label="Pairings" className="divide-y rounded-lg border">
            {pairings.data.map((pairing) => (
              <PairingRow key={pairing.id} pairing={pairing} />
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

function NewToken({ pairing, onDone }: { pairing: CopilotPairingCreated; onDone: () => void }) {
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

function PairingRow({ pairing }: { pairing: CopilotPairing }) {
  const revoke = useRevokePairing();
  const name = pairing.label ?? "Unnamed browser";

  return (
    <li className="flex items-center justify-between gap-4 px-3 py-2">
      <div className="min-w-0">
        <p className="truncate font-medium">{name}</p>
        <p className="text-muted-foreground text-xs">
          Paired {timeAgo(pairing.created_at)}
          {" · "}
          {pairing.last_used_at ? `last used ${timeAgo(pairing.last_used_at)}` : "never used"}
        </p>
      </div>
      {pairing.revoked_at ? (
        <Badge variant="outline">Revoked</Badge>
      ) : (
        <Button
          size="sm"
          variant="outline"
          disabled={revoke.isPending}
          aria-label={`Revoke ${name}`}
          onClick={() => revoke.mutate(pairing.id)}
        >
          Revoke
        </Button>
      )}
    </li>
  );
}
