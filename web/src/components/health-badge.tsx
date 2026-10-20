"use client";

import { useEffect, useState } from "react";

import { apiFetch, type Health } from "@/lib/api";

type State = { kind: "loading" } | { kind: "ready"; health: Health } | { kind: "down" };

export function HealthBadge() {
  const [state, setState] = useState<State>({ kind: "loading" });

  useEffect(() => {
    let cancelled = false;
    apiFetch<Health>("/health")
      .then((health) => !cancelled && setState({ kind: "ready", health }))
      .catch(() => !cancelled && setState({ kind: "down" }));
    return () => {
      cancelled = true;
    };
  }, []);

  const label =
    state.kind === "loading"
      ? "checking"
      : state.kind === "down"
        ? "api unreachable"
        : state.health.status === "ok"
          ? `api ${state.health.version}`
          : "database down";
  const ok = state.kind === "ready" && state.health.status === "ok";

  return (
    <span
      role="status"
      className={`inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs ${
        ok ? "border-emerald-500/40 text-emerald-600" : "border-zinc-400/40 text-zinc-500"
      }`}
    >
      <span className={`size-2 rounded-full ${ok ? "bg-emerald-500" : "bg-zinc-400"}`} />
      {label}
    </span>
  );
}
