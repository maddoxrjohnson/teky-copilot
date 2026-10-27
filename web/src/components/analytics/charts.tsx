"use client";

import { useState } from "react";

import type { Analytics, RateRow, WeekActivity } from "@/lib/api/types";
import { humanize } from "@/lib/format";
import { cn } from "@/lib/utils";

export function percent(rate: number | null | undefined) {
  return rate == null ? "–" : `${Math.round(rate * 100)}%`;
}

const STAGE_LABELS: Record<string, string> = {
  discovered: "Jobs discovered",
  matched: "Matched",
  tailored: "Tailored",
  approved: "Approved",
  submitted: "Submitted",
  response: "Heard back",
};

export function stageLabel(stage: string) {
  return STAGE_LABELS[stage] ?? humanize(stage);
}

/** A row that opens what it's made of when there's somewhere to open it. */
function Row({
  onSelect,
  label,
  className,
  children,
}: {
  onSelect?: () => void;
  label: string;
  className: string;
  children: React.ReactNode;
}) {
  if (!onSelect) return <div className={className}>{children}</div>;
  return (
    <button
      type="button"
      onClick={onSelect}
      aria-label={`Show ${label}`}
      className={cn(
        className,
        "hover:bg-muted/60 -mx-1.5 w-[calc(100%+0.75rem)] rounded-md px-1.5 py-0.5 text-left",
      )}
    >
      {children}
    </button>
  );
}

export function FunnelChart({
  funnel,
  onSelect,
}: {
  funnel: Analytics["funnel"];
  /** Stages made of applications open to them; jobs discovered aren't applications. */
  onSelect?: (stage: string) => void;
}) {
  const widest = Math.max(1, ...funnel.map((s) => s.count));
  return (
    <ol className="space-y-2.5" aria-label="Funnel">
      {funnel.map((stage, i) => {
        const previous = i > 0 ? funnel[i - 1].count : null;
        const kept = previous ? stage.count / previous : null;
        const select =
          onSelect && stage.stage !== "discovered" ? () => onSelect(stage.stage) : undefined;
        return (
          <li key={stage.stage}>
            <Row
              onSelect={select}
              label={stageLabel(stage.stage)}
              className="grid grid-cols-[7.5rem_minmax(0,1fr)_5.5rem] gap-3"
            >
              <span className="text-muted-foreground truncate text-sm">
                {stageLabel(stage.stage)}
              </span>
              <span className="bg-muted relative h-5 overflow-hidden rounded-sm">
                <span
                  className="bg-series-1 absolute inset-y-0 left-0 rounded-r-sm"
                  style={{ width: `${(stage.count / widest) * 100}%` }}
                />
              </span>
              <span className="text-sm tabular-nums">
                <span className="font-medium">{stage.count}</span>
                {kept !== null && (
                  <span className="text-muted-foreground ml-1.5 text-xs" title="Of the stage above">
                    {percent(kept)}
                  </span>
                )}
              </span>
            </Row>
          </li>
        );
      })}
    </ol>
  );
}

function sentenceCase(key: string) {
  const text = humanize(key);
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function RateBars({
  rows,
  label,
  empty,
  noun = "responded",
  name = sentenceCase,
  onSelect,
}: {
  rows: RateRow[];
  label: string;
  empty: string;
  noun?: string;
  name?: (key: string) => string;
  onSelect?: (key: string) => void;
}) {
  if (!rows.length) return <p className="text-muted-foreground text-sm">{empty}</p>;
  return (
    <ul className="space-y-3" aria-label={label}>
      {rows.map((row) => (
        <li key={row.key}>
          <Row
            onSelect={onSelect && (() => onSelect(row.key))}
            label={name(row.key)}
            className="block space-y-1"
          >
            <div className="flex items-baseline justify-between gap-2 text-sm">
              <span className="truncate">{name(row.key)}</span>
              <span className="tabular-nums">
                <span className="font-medium">{percent(row.rate)}</span>
                <span className="text-muted-foreground ml-1.5 text-xs">
                  {row.responded} of {row.total} {noun}
                </span>
              </span>
            </div>
            <div className="bg-muted h-2 overflow-hidden rounded-full">
              <div
                className="bg-series-1 h-full rounded-full"
                style={{ width: `${(row.rate ?? 0) * 100}%` }}
              />
            </div>
          </Row>
        </li>
      ))}
    </ul>
  );
}

type Series = { key: "discovered" | "submitted" | "responses"; label: string; className: string };

const WEEKLY_SERIES: Series[] = [
  { key: "discovered", label: "Jobs discovered", className: "stroke-series-1 fill-series-1" },
  { key: "submitted", label: "Submitted", className: "stroke-series-2 fill-series-2" },
  { key: "responses", label: "Responses", className: "stroke-series-3 fill-series-3" },
];
const SWATCH = ["bg-series-1", "bg-series-2", "bg-series-3"];

// Responses count application outcomes and outreach replies together.
function weekValue(week: WeekActivity, key: Series["key"]) {
  return key === "responses" ? week.responses + week.replies : week[key];
}

const W = 640;
const H = 200;
const PAD = { top: 12, right: 16, bottom: 28, left: 36 };

/** A round top for the axis that's even, so the middle tick is a whole count too. */
export function niceMax(value: number) {
  if (value <= 4) return 4;
  const step = 10 ** Math.floor(Math.log10(value));
  const top = Math.ceil(value / step) * step;
  return top % 2 ? top + step : top;
}

export function WeeklyChart({ weeks }: { weeks: WeekActivity[] }) {
  const [active, setActive] = useState<number | null>(null);
  const top = niceMax(
    Math.max(0, ...weeks.flatMap((w) => WEEKLY_SERIES.map((s) => weekValue(w, s.key)))),
  );
  const plotW = W - PAD.left - PAD.right;
  const plotH = H - PAD.top - PAD.bottom;
  const x = (i: number) =>
    PAD.left + (weeks.length > 1 ? (i / (weeks.length - 1)) * plotW : plotW / 2);
  const y = (v: number) => PAD.top + plotH - (v / top) * plotH;
  const slot = plotW / Math.max(weeks.length, 1);
  const labelEvery = Math.ceil(weeks.length / 6);
  const hovered = active === null ? null : weeks[active];

  return (
    <figure className="space-y-3">
      <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs" aria-label="Legend">
        {WEEKLY_SERIES.map((s, i) => (
          <li key={s.key} className="text-muted-foreground flex items-center gap-1.5">
            <span aria-hidden className={cn("size-2.5 rounded-full", SWATCH[i])} />
            {s.label}
          </li>
        ))}
      </ul>
      <div className="relative">
        <svg
          viewBox={`0 0 ${W} ${H}`}
          className="w-full overflow-visible"
          role="img"
          aria-label="Weekly activity"
          onMouseLeave={() => setActive(null)}
        >
          {[0, top / 2, top].map((tick) => (
            <g key={tick}>
              <line
                x1={PAD.left}
                x2={W - PAD.right}
                y1={y(tick)}
                y2={y(tick)}
                className="stroke-border"
              />
              <text
                x={PAD.left - 6}
                y={y(tick)}
                dy="0.32em"
                textAnchor="end"
                className="fill-muted-foreground text-[13px]"
              >
                {tick}
              </text>
            </g>
          ))}
          {weeks.map((w, i) =>
            i % labelEvery === 0 ? (
              <text
                key={w.week_start}
                x={x(i)}
                y={H - 6}
                textAnchor="middle"
                className="fill-muted-foreground text-[13px]"
              >
                {shortDate(w.week_start)}
              </text>
            ) : null,
          )}
          {active !== null && (
            <line
              x1={x(active)}
              x2={x(active)}
              y1={PAD.top}
              y2={PAD.top + plotH}
              className="stroke-muted-foreground/50"
            />
          )}
          {WEEKLY_SERIES.map((s) => (
            <g key={s.key} className={s.className}>
              <polyline
                fill="none"
                strokeWidth={2}
                strokeLinejoin="round"
                strokeLinecap="round"
                points={weeks.map((w, i) => `${x(i)},${y(weekValue(w, s.key))}`).join(" ")}
              />
              {active !== null && (
                <circle
                  cx={x(active)}
                  cy={y(weekValue(weeks[active], s.key))}
                  r={4}
                  className="stroke-card"
                  strokeWidth={2}
                />
              )}
            </g>
          ))}
          {weeks.map((w, i) => (
            <rect
              key={w.week_start}
              data-testid="week-target"
              x={x(i) - slot / 2}
              y={0}
              width={slot}
              height={H}
              fill="transparent"
              onMouseEnter={() => setActive(i)}
            />
          ))}
        </svg>
        {hovered && active !== null && (
          <div
            role="tooltip"
            className="bg-popover text-popover-foreground pointer-events-none absolute top-0 z-10 w-44 -translate-x-1/2 rounded-md border p-2 text-xs shadow-md"
            style={{ left: `${Math.min(Math.max((x(active) / W) * 100, 15), 85)}%` }}
          >
            <p className="mb-1 font-medium">Week of {longDate(hovered.week_start)}</p>
            {WEEKLY_SERIES.map((s, i) => (
              <p key={s.key} className="flex items-center justify-between gap-2">
                <span className="text-muted-foreground flex items-center gap-1.5">
                  <span aria-hidden className={cn("size-2 rounded-full", SWATCH[i])} />
                  {s.label}
                </span>
                <span className="tabular-nums">{weekValue(hovered, s.key)}</span>
              </p>
            ))}
          </div>
        )}
      </div>
      <details className="text-xs">
        <summary className="text-muted-foreground cursor-pointer">Show as a table</summary>
        <table className="mt-2 w-full text-left tabular-nums">
          <thead className="text-muted-foreground">
            <tr>
              <th className="py-1 font-normal">Week of</th>
              <th className="py-1 font-normal">Discovered</th>
              <th className="py-1 font-normal">Submitted</th>
              <th className="py-1 font-normal">Responses</th>
              <th className="py-1 font-normal">Outreach sent</th>
              <th className="py-1 font-normal">Replies</th>
            </tr>
          </thead>
          <tbody>
            {weeks.map((w) => (
              <tr key={w.week_start} className="border-t">
                <td className="py-1">{longDate(w.week_start)}</td>
                <td className="py-1">{w.discovered}</td>
                <td className="py-1">{w.submitted}</td>
                <td className="py-1">{w.responses}</td>
                <td className="py-1">{w.outreach_sent}</td>
                <td className="py-1">{w.replies}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}

// Weeks are UTC dates, so they're formatted in UTC to keep them from slipping a day.
const shortFormat = new Intl.DateTimeFormat("en", {
  month: "short",
  day: "numeric",
  timeZone: "UTC",
});
const longFormat = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeZone: "UTC" });

function shortDate(day: string) {
  return shortFormat.format(new Date(`${day}T00:00:00Z`));
}

function longDate(day: string) {
  return longFormat.format(new Date(`${day}T00:00:00Z`));
}

export function ResponseTimeChart({ timing }: { timing: Analytics["time_to_response"] }) {
  const widest = Math.max(1, ...timing.buckets.flatMap((b) => [b.applications, b.outreach]));
  const rows = [
    { key: "applications", label: "Applications", swatch: SWATCH[0] },
    { key: "outreach", label: "Outreach", swatch: SWATCH[1] },
  ] as const;
  return (
    <div className="space-y-3">
      <ul className="flex flex-wrap gap-x-4 gap-y-1 text-xs" aria-label="Legend">
        {rows.map((r) => (
          <li key={r.key} className="text-muted-foreground flex items-center gap-1.5">
            <span aria-hidden className={cn("size-2.5 rounded-full", r.swatch)} />
            {r.label}
          </li>
        ))}
      </ul>
      <ul className="space-y-2">
        {timing.buckets.map((bucket) => (
          <li key={bucket.label} className="grid grid-cols-[5rem_minmax(0,1fr)] items-center gap-3">
            <span className="text-muted-foreground text-xs">{bucket.label}</span>
            <span className="space-y-0.5">
              {rows.map((r) => (
                <span
                  key={r.key}
                  className="flex items-center gap-2"
                  title={`${r.label}: ${bucket[r.key]}`}
                >
                  <span
                    className={cn("h-2 rounded-r-sm", r.swatch)}
                    style={{ width: `${(bucket[r.key] / widest) * 85}%` }}
                  />
                  <span className="text-muted-foreground text-[11px] tabular-nums">
                    {bucket[r.key] || ""}
                  </span>
                </span>
              ))}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}
