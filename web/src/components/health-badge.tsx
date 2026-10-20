"use client";

import { cn } from "@/lib/utils";
import { useHealth } from "@/lib/queries/health";

export function HealthBadge() {
  const { data: health, isPending, isError } = useHealth();

  const label = isPending
    ? "checking"
    : isError
      ? "api unreachable"
      : health.status === "ok"
        ? `api ${health.version}`
        : "database down";
  const ok = health?.status === "ok" && !isError;

  return (
    <span
      role="status"
      className={cn(
        "inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs",
        ok
          ? "border-emerald-500/40 text-emerald-700 dark:text-emerald-400"
          : "border-border text-muted-foreground",
      )}
    >
      <span
        aria-hidden
        className={cn("size-2 rounded-full", ok ? "bg-emerald-500" : "bg-muted-foreground")}
      />
      {label}
    </span>
  );
}
