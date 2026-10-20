import { cn } from "@/lib/utils";

export function FitScore({
  score,
  provisional = false,
  className,
}: {
  score: number | null;
  /** Scored without a description, from the title, company and location alone. */
  provisional?: boolean;
  className?: string;
}) {
  if (score === null) {
    return <span className="text-muted-foreground text-xs">Unscored</span>;
  }
  const percent = Math.round(Math.min(1, Math.max(0, score)) * 100);

  return (
    <div className={cn("flex items-center gap-2", className)}>
      <div aria-hidden className="bg-muted h-1.5 w-16 overflow-hidden rounded-full">
        <div
          className={cn(
            "h-full rounded-full",
            percent >= 75 ? "bg-emerald-500" : percent >= 50 ? "bg-amber-500" : "bg-rose-500",
          )}
          style={{ width: `${percent}%` }}
        />
      </div>
      <span className="text-xs tabular-nums">
        {percent}
        <span className="sr-only">% fit</span>
      </span>
      {provisional && (
        <span
          className="text-muted-foreground text-xs italic"
          title="Scored from the title alone; a description will rescore it"
        >
          provisional
        </span>
      )}
    </div>
  );
}
