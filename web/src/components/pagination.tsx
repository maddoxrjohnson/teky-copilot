"use client";

import { ChevronLeftIcon, ChevronRightIcon } from "lucide-react";
import { useEffect } from "react";

import { Button } from "@/components/ui/button";

export function Pagination({
  total,
  limit,
  offset,
  onOffsetChange,
  label = "Pagination",
}: {
  total: number;
  limit: number;
  offset: number;
  onOffsetChange: (offset: number) => void;
  label?: string;
}) {
  const outOfRange = total > 0 && offset >= total;

  // A stale or hand-edited ?page= can point past the end; land on the last real page instead.
  useEffect(() => {
    if (outOfRange) onOffsetChange(Math.floor((total - 1) / limit) * limit);
  }, [outOfRange, total, limit, onOffsetChange]);

  if (total === 0 || outOfRange) return null;
  const first = offset + 1;
  const last = Math.min(offset + limit, total);

  return (
    <nav aria-label={label} className="flex items-center justify-between gap-4 pt-4 text-sm">
      <p className="text-muted-foreground" aria-live="polite">
        {first}–{last} of {total}
      </p>
      <div className="flex gap-2">
        <Button
          variant="outline"
          size="sm"
          disabled={offset === 0}
          onClick={() => onOffsetChange(Math.max(0, offset - limit))}
        >
          <ChevronLeftIcon aria-hidden />
          Previous
        </Button>
        <Button
          variant="outline"
          size="sm"
          disabled={last >= total}
          onClick={() => onOffsetChange(offset + limit)}
        >
          Next
          <ChevronRightIcon aria-hidden />
        </Button>
      </div>
    </nav>
  );
}
