"use client";

import { PlugIcon } from "lucide-react";
import { useId, useState, type FormEvent } from "react";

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

import { InstallExtension } from "./install-extension";
import { PairingToken } from "./pairing-token";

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
        <details open={pairings.data?.length === 0} className="space-y-3 text-sm">
          <summary className="cursor-pointer font-medium">How to install the extension</summary>
          <InstallExtension />
        </details>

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

        {created && <PairingToken pairing={created} onDone={() => setCreated(null)} />}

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
