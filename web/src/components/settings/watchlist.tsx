"use client";

import { PlusIcon } from "lucide-react";
import { useId, useState, type FormEvent } from "react";

import { ErrorState } from "@/components/error-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import type { WatchedCompany } from "@/lib/api/types";
import { plural, timeAgo } from "@/lib/format";
import { useAddWatched, useSetWatched, useWatchlist } from "@/lib/queries/watchlist";

export function Watchlist() {
  const watchlist = useWatchlist();
  const add = useAddWatched();
  const [entry, setEntry] = useState("");
  const entryId = useId();

  function submit(event: FormEvent) {
    event.preventDefault();
    const text = entry.trim();
    if (!text) return;
    add.mutate(/^https?:\/\//i.test(text) ? { careers_url: text } : { name: text }, {
      onSuccess: () => setEntry(""),
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>
          <h2>Watched companies</h2>
        </CardTitle>
        <CardDescription>
          Teky reads these companies’ job boards every hour and adds new jobs that fit your titles.
          Add one by name or by its careers page.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <form onSubmit={submit} className="flex flex-wrap items-end gap-2">
          <div className="min-w-48 flex-1 space-y-1">
            <Label htmlFor={entryId}>Company name or careers page URL</Label>
            <Input
              id={entryId}
              value={entry}
              placeholder="Acme Robotics"
              onChange={(event) => setEntry(event.target.value)}
            />
          </div>
          <Button type="submit" disabled={add.isPending || !entry.trim()}>
            <PlusIcon aria-hidden />
            {add.isPending ? "Looking for the board…" : "Add company"}
          </Button>
        </form>
        {watchlist.isPending ? (
          <div className="space-y-2" aria-busy="true" aria-label="Loading">
            <Skeleton className="h-4 w-1/2" />
            <Skeleton className="h-4 w-1/3" />
          </div>
        ) : watchlist.isError ? (
          <ErrorState
            title="Couldn’t load the watched companies."
            error={watchlist.error}
            onRetry={watchlist.refetch}
          />
        ) : watchlist.data.items.length === 0 ? (
          <p className="text-muted-foreground text-sm">No company is being watched yet.</p>
        ) : (
          <ul aria-label="Watched companies" className="divide-y rounded-lg border">
            {watchlist.data.items.map((company) => (
              <WatchedRow key={company.company_id} company={company} />
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}

function WatchedRow({ company }: { company: WatchedCompany }) {
  const setWatched = useSetWatched();
  const board = company.ats_provider
    ? `${company.ats_provider}${company.ats_slug ? ` · ${company.ats_slug}` : ""}`
    : "no board found";

  return (
    <li className="flex items-center justify-between gap-4 px-3 py-2">
      <div className="min-w-0">
        <p className="truncate font-medium">
          {company.name}
          {!company.watched && (
            <Badge variant="outline" className="ml-2">
              Off
            </Badge>
          )}
        </p>
        <p className="text-muted-foreground text-xs">
          {board}
          {" · "}
          {company.board_polled_at
            ? `polled ${timeAgo(company.board_polled_at)}`
            : "not polled yet"}
          {" · "}
          {plural(company.open_jobs, "open job")}
        </p>
        {company.board_poll_error && (
          <Badge variant="destructive" className="mt-1 max-w-full truncate">
            Last poll failed: {company.board_poll_error}
          </Badge>
        )}
      </div>
      <Button
        size="sm"
        variant="outline"
        disabled={setWatched.isPending}
        aria-label={`${company.watched ? "Stop watching" : "Watch"} ${company.name}`}
        onClick={() => setWatched.mutate({ id: company.company_id, watched: !company.watched })}
      >
        {company.watched ? "Stop watching" : "Watch"}
      </Button>
    </li>
  );
}
