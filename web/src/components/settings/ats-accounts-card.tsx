"use client";

import { CopyIcon, EyeIcon, EyeOffIcon } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { ErrorState } from "@/components/error-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import type { AtsAccount } from "@/lib/api/types";
import { formatDate, timeAgo } from "@/lib/format";
import { useAtsAccounts, useMarkAccountFixed, useRevealPassword } from "@/lib/queries/settings";

export function AtsAccountsCard() {
  const accounts = useAtsAccounts();

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Accounts Teky created</h2>
        </CardTitle>
        <CardDescription>
          Workday wants an account on each company’s site. Teky makes one with your profile’s email
          and a long random password, kept encrypted with TEKY_SECRET_KEY.
        </CardDescription>
      </CardHeader>
      <CardContent>
        {accounts.isPending ? (
          <div className="space-y-2" aria-busy="true" aria-label="Loading">
            <Skeleton className="h-4 w-1/2" />
            <Skeleton className="h-4 w-1/3" />
          </div>
        ) : accounts.isError ? (
          <ErrorState
            title="Couldn’t load the accounts."
            error={accounts.error}
            onRetry={accounts.refetch}
          />
        ) : accounts.data.length === 0 ? (
          <p className="text-muted-foreground text-sm">Teky hasn’t made any accounts yet.</p>
        ) : (
          <ul aria-label="Accounts" className="divide-y rounded-lg border">
            {accounts.data.map((account) => (
              <AccountRow key={account.id} account={account} />
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

function AccountRow({ account }: { account: AtsAccount }) {
  const reveal = useRevealPassword();
  const markFixed = useMarkAccountFixed();
  const [password, setPassword] = useState<string | null>(null);

  function fixed() {
    markFixed.mutate(account.id, {
      onError: (error) => toast.error("Couldn’t mark it fixed", { description: error.message }),
    });
  }

  function toggle() {
    if (password !== null) {
      setPassword(null);
      return;
    }
    reveal.mutate(account.id, {
      onSuccess: (shown) => setPassword(shown.password),
      onError: (error) => toast.error("Couldn’t show the password", { description: error.message }),
    });
  }

  async function copy() {
    if (password === null) return;
    try {
      await navigator.clipboard.writeText(password);
      toast.success("Password copied");
    } catch {
      toast.error("Couldn’t copy; select the password and copy it yourself");
    }
  }

  return (
    <li className="space-y-2 px-3 py-2">
      <div className="flex items-center justify-between gap-4">
        <div className="min-w-0">
          <p className="truncate font-medium">{account.tenant}</p>
          <p className="text-muted-foreground truncate text-xs">
            {account.email}
            {" · "}made {formatDate(account.created_at)}
            {account.last_used_at && ` · last used ${timeAgo(account.last_used_at)}`}
          </p>
        </div>
        <div className="flex shrink-0 items-center gap-2">
          {account.reset_failed_at && (
            <>
              <Badge
                variant="destructive"
                title="Teky stopped here after a sign-in or sign-up it couldn’t confirm; check the account on the site, then mark it fixed"
              >
                Stopped
              </Badge>
              <Button
                size="sm"
                variant="outline"
                disabled={markFixed.isPending}
                aria-label={`Mark ${account.tenant} fixed`}
                onClick={fixed}
              >
                Mark fixed
              </Button>
            </>
          )}
          {account.verified_at ? (
            <Badge variant="outline" title={`Verified ${formatDate(account.verified_at)}`}>
              Verified
            </Badge>
          ) : (
            <Badge variant="outline">Not verified</Badge>
          )}
          <Button
            size="sm"
            variant="outline"
            disabled={reveal.isPending}
            aria-label={`${password === null ? "Show" : "Hide"} the password for ${account.tenant}`}
            onClick={toggle}
          >
            {password === null ? <EyeIcon aria-hidden /> : <EyeOffIcon aria-hidden />}
            {password === null ? "Show password" : "Hide"}
          </Button>
        </div>
      </div>
      {password !== null && (
        <div className="flex items-center gap-2">
          <code
            aria-label={`Password for ${account.tenant}`}
            className="bg-muted rounded px-2 py-1 text-sm break-all"
          >
            {password}
          </code>
          <Button type="button" size="sm" variant="ghost" onClick={copy}>
            <CopyIcon aria-hidden />
            Copy
          </Button>
        </div>
      )}
    </li>
  );
}
